"""Environment-file (``.env``) configuration loading for pymail-lite.

The file is deliberately parsed without third-party dependencies.  Values from
the real process environment override values from the file; the original
``.env`` values are attached to the returned mapping as ``.dotenv`` so the
password lookup can use them without mutating ``os.environ``.
"""

import getpass
import math
import os
import re
import stat
import sys


DEFAULT_ENV_FILE = ".env"
USER_ENV_PATH = "~/.config/pymail-lite/.env"
ENV_EXAMPLE_FILE = ".env.example"

# Every field below is required in the .env file.  Keeping the list explicit
# makes a typo fail early instead of silently falling back to an example host.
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

# Names of the environment variables that hold each setting.  A real process
# environment variable with the same name overrides the value in the .env
# file.  The PYMAIL_ prefix avoids collisions such as Windows' built-in
# USERNAME variable.
ENV_NAMES = {
    "imap_host": "PYMAIL_IMAP_HOST",
    "imap_port": "PYMAIL_IMAP_PORT",
    "username": "PYMAIL_USERNAME",
    "password_env": "PYMAIL_PASSWORD_ENV",
    "mailbox": "PYMAIL_MAILBOX",
    "fetch_limit": "PYMAIL_FETCH_LIMIT",
    "mark_seen_on_open": "PYMAIL_MARK_SEEN_ON_OPEN",
    "cache_db": "PYMAIL_CACHE_DB",
    "socket_timeout": "PYMAIL_SOCKET_TIMEOUT",
}

_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")


class ConfigError(Exception):
    """Raised when the environment file is missing or invalid."""


class Config(dict):
    """Validated settings plus the raw values read from the .env file.

    ``dotenv`` is an attribute rather than a key, so iterating the config only
    yields the public settings.  It lets the password lookup honour a password
    placed in .env while a real environment variable still takes precedence.
    """

    def __init__(self, data=None, *, dotenv=None):
        super().__init__(data or {})
        self.dotenv = dict(dotenv or {})


def _is_int(value):
    """Return True for real integers, but not for booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _text_field(data, name, *, strip=False):
    value = data.get(name)
    if not isinstance(value, str):
        raise ConfigError("Config field {!r} must be a string".format(name))
    # Check controls before trimming: a trailing CR/LF in a host or username
    # must be rejected, not silently "fixed" into a valid-looking value.
    if _has_control_chars(value):
        raise ConfigError(
            "Config field {!r} must not contain control characters".format(name)
        )
    if strip:
        value = value.strip()
    if not value or not value.strip():
        raise ConfigError("Config field {!r} must not be empty".format(name))
    return value


def validate_config(data):
    """Validate a typed config mapping and return a normalized :class:`Config`.

    All fields listed in :data:`REQUIRED_FIELDS` are mandatory.  Unknown fields
    are ignored.  A ``.dotenv`` attribute on a :class:`Config` is preserved.
    """
    if not isinstance(data, dict):
        raise ConfigError("Config must be a mapping")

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

    return Config(config, dotenv=getattr(data, "dotenv", None))


def _parse_env_value(raw, source, line_number):
    """Parse one value from a .env assignment with the given context."""
    stripped = raw.lstrip()
    if not stripped.strip():
        return ""

    if stripped[0] in ("'", '"'):
        quote = stripped[0]
        if quote == "'":
            end = stripped.find("'", 1)
            if end == -1:
                raise ConfigError(
                    "{}:{}: unterminated single-quoted value".format(
                        source, line_number
                    )
                )
            result = stripped[1:end]
            trailing = stripped[end + 1 :].strip()
        else:
            # Only backslash and double-quote escapes are interpreted.  This
            # keeps Windows paths such as "C:\Users\name" intact.
            chars = []
            index = 1
            closed = False
            while index < len(stripped):
                char = stripped[index]
                if char == "\\" and index + 1 < len(stripped):
                    following = stripped[index + 1]
                    if following in ('\\', '"'):
                        chars.append(following)
                        index += 2
                        continue
                if char == '"':
                    closed = True
                    index += 1
                    break
                chars.append(char)
                index += 1
            if not closed:
                raise ConfigError(
                    "{}:{}: unterminated double-quoted value".format(
                        source, line_number
                    )
                )
            result = "".join(chars)
            trailing = stripped[index:].strip()
        if trailing and not trailing.startswith("#"):
            raise ConfigError(
                "{}:{}: unexpected text after closing quote".format(
                    source, line_number
                )
            )
        return result

    # Unquoted: a '#' starts an inline comment only when preceded by
    # whitespace.  That keeps values such as "abc#123" and "#literal" intact.
    cut = None
    for index in range(1, len(raw)):
        if raw[index] == "#" and raw[index - 1].isspace():
            cut = index
            break
    if cut is not None:
        raw = raw[:cut]
    return raw.strip()


def parse_env_text(text, source=".env"):
    """Parse dotenv text into a dict; keys are normalized to upper case."""
    values = {}
    if text.startswith("\ufeff"):
        text = text[1:]

    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export") and (
            len(line) == 6 or line[6].isspace()
        ):
            line = line[6:].lstrip()

        if "=" not in line:
            raise ConfigError(
                "{}:{}: expected KEY=VALUE".format(source, line_number)
            )
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            raise ConfigError(
                "{}:{}: invalid variable name {!r}".format(
                    source, line_number, key
                )
            )
        values[key.upper()] = _parse_env_value(
            raw_value, source, line_number
        )

    return values


def load_env_file(path):
    """Read and parse an environment file, raising ConfigError on failure."""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            text = handle.read()
    except FileNotFoundError:
        raise ConfigError(
            "Environment file not found: {}. Copy {} to .env and fill in "
            "the connection settings, or pass --env-file PATH.".format(
                path, ENV_EXAMPLE_FILE
            )
        ) from None
    except OSError as exc:
        raise ConfigError(
            "Cannot read environment file {}: {}".format(path, exc)
        ) from None
    except UnicodeDecodeError as exc:
        raise ConfigError(
            "Environment file {} is not valid UTF-8: {}. Save it as UTF-8 "
            "(for example, use VS Code or PowerShell Out-File -Encoding utf8).".format(
                path, exc
            )
        ) from None
    return parse_env_text(text, source=path)


def find_env_file(path=None):
    """Resolve the .env path.

    Order: explicit path, project root (the checkout containing ``src`` and
    ``pyproject.toml``), current working directory if different, then the user
    config directory.  Anchoring the first candidate to the project root means
    a console script launched from ``src`` still finds the checkout's .env.
    """
    if path is not None:
        return os.path.abspath(os.path.expanduser(str(path)))

    candidates = _env_candidates()
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    raise ConfigError(
        "Environment file not found. Looked for: {}. Copy {} to .env in the "
        "project root and fill in the connection settings, or pass "
        "--env-file PATH.".format(
            ", ".join(candidates), ENV_EXAMPLE_FILE
        )
    )


def find_project_root():
    """Return the source checkout root when running from ``src/py_email_client``.

    Editable uv installs keep ``__file__`` under the checkout, so this finds
    the directory containing pyproject.toml even if the process cwd is src/.
    For a non-editable wheel this returns ``None`` and discovery falls back to
    the current working directory and the user config directory.
    """
    package_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(package_dir) != "py_email_client":
        return None
    src_dir = os.path.dirname(package_dir)
    if os.path.basename(src_dir) != "src":
        return None
    root = os.path.dirname(src_dir)
    if os.path.isfile(os.path.join(root, "pyproject.toml")):
        return root
    return None


def _env_candidates():
    """Return .env candidates in priority order, without duplicates."""
    candidates = []
    project_root = find_project_root()
    if project_root:
        candidates.append(os.path.join(project_root, DEFAULT_ENV_FILE))
    cwd_candidate = os.path.abspath(DEFAULT_ENV_FILE)
    if cwd_candidate not in candidates:
        candidates.append(cwd_candidate)
    user_candidate = os.path.abspath(os.path.expanduser(USER_ENV_PATH))
    if user_candidate not in candidates:
        candidates.append(user_candidate)
    return candidates


def _coerce_setting(field, env_name, raw):
    """Convert a raw environment string to the type validate_config expects."""
    text = str(raw).strip()
    if field in ("imap_port", "fetch_limit"):
        try:
            return int(text)
        except (TypeError, ValueError):
            raise ConfigError(
                "Environment variable {} must be an integer".format(env_name)
            ) from None

    if field == "socket_timeout":
        try:
            return float(text)
        except (TypeError, ValueError):
            raise ConfigError(
                "Environment variable {} must be a number greater than 0".format(
                    env_name
                )
            ) from None

    if field == "mark_seen_on_open":
        lowered = text.lower()
        if lowered in _TRUE_WORDS:
            return True
        if lowered in _FALSE_WORDS:
            return False
        raise ConfigError(
            "Environment variable {} must be true/false, 1/0, yes/no or on/off".format(
                env_name
            )
        )

    return raw


def load_config(path=None):
    """Load, type-check and validate the .env file.

    Real process environment variables override values from the file.  The
    returned :class:`Config` also keeps the raw file values in ``.dotenv`` for
    the password lookup.  Raises :class:`ConfigError` with a user-facing
    message on every failure.
    """
    env_path = find_env_file(path)
    env_values = load_env_file(env_path)
    check_env_permissions(env_path)

    data = {}
    missing = []
    try:
        for field, env_name in ENV_NAMES.items():
            if env_name in os.environ:
                raw = os.environ[env_name]
            elif env_name in env_values:
                raw = env_values[env_name]
            else:
                missing.append(env_name)
                continue
            data[field] = _coerce_setting(field, env_name, raw)
    except ConfigError as exc:
        raise ConfigError(
            "Invalid configuration in {}: {}".format(env_path, exc)
        ) from None

    if missing:
        raise ConfigError(
            "Missing required variable(s) in {}: {}. See {}.".format(
                env_path, ", ".join(missing), ENV_EXAMPLE_FILE
            )
        )

    try:
        return validate_config(Config(data, dotenv=env_values))
    except ConfigError as exc:
        raise ConfigError(
            "Invalid environment file {}: {}".format(env_path, exc)
        ) from None


def check_env_permissions(path):
    """Warn when the .env file is readable by group/other users (POSIX only)."""
    if os.name != "posix":
        return
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return
    if mode & 0o077:
        print(
            "pymail-lite: warning: {path} has mode {mode:04o}; "
            "it should be private (chmod 600 {path})".format(
                path=path, mode=mode
            ),
            file=sys.stderr,
        )


# Kept as an alias for code/tests that used the old name.
check_config_permissions = check_env_permissions


def get_imap_password(config):
    """Return the IMAP password from real env, the .env file, or a prompt.

    A real environment variable named by ``password_env`` wins over a value in
    the .env file.  Returns ``None`` if the user could not be prompted (EOF) or
    entered an empty password.  KeyboardInterrupt is allowed to propagate.
    """
    env_name = config["password_env"]
    password = os.environ.get(env_name)
    if not password:
        dotenv = getattr(config, "dotenv", None) or {}
        password = dotenv.get(env_name) or dotenv.get(env_name.upper())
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
