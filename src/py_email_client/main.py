"""Command-line entry point for pymail-lite."""

import argparse
import sys
from datetime import datetime

from .cache import CacheError, MailCache
from .config import (
    ConfigError,
    get_imap_password,
    load_config,
    validate_config,
)
from .imap_client import ImapClient, ImapError
from .ui_curses import UiError, curses_available, run_ui, short_error_text


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="pymail-lite",
        description="Lightweight terminal IMAP email reader (pymail-lite).",
    )
    parser.add_argument(
        "--env-file",
        "--config",
        dest="env_file",
        default=None,
        metavar="PATH",
        help=(
            "path to the .env file (default: ./.env, then "
            "~/.config/pymail-lite/.env); --config is accepted as an alias"
        ),
    )
    parser.add_argument(
        "--mailbox",
        metavar="NAME",
        help="override PYMAIL_MAILBOX (for example INBOX)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="override PYMAIL_FETCH_LIMIT (number of newest headers to load)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="do not connect to IMAP or prompt for a password; use SQLite only",
    )
    return parser


def _interactive_terminal():
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _load_and_validate(args):
    config = load_config(args.env_file)
    if args.mailbox is not None:
        config["mailbox"] = args.mailbox
    if args.limit is not None:
        config["fetch_limit"] = args.limit
    try:
        config = validate_config(config)
    except ConfigError as exc:
        raise ConfigError(
            "Invalid command-line override: {}".format(exc)
        ) from None
    return config


def _connect_and_fetch(config, cache, client):
    """Connect, fetch the newest headers and save them; returns status text."""
    client.connect()
    uids = client.fetch_latest_uids(config["mailbox"], config["fetch_limit"])
    headers = client.fetch_headers(uids) if uids else []
    cache.upsert_headers(config["mailbox"], headers)
    return "Updated " + datetime.now().strftime("%H:%M:%S")


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cache = None
    client = None
    try:
        try:
            config = _load_and_validate(args)
            cache = MailCache(config["cache_db"])
        except (ConfigError, CacheError) as exc:
            print(
                "pymail-lite: " + short_error_text(exc, 500),
                file=sys.stderr,
            )
            return 2

        if not curses_available():
            print(
                "pymail-lite: curses is unavailable. On Linux use a Python "
                "build with curses support. On Windows run through uv "
                "(uv sync, then uv run pymail-lite), which installs "
                "windows-curses.",
                file=sys.stderr,
            )
            return 2
        if not _interactive_terminal():
            print(
                "pymail-lite: an interactive terminal is required "
                "(stdin and stdout must be a TTY)",
                file=sys.stderr,
            )
            return 2

        offline = bool(args.offline)
        initial_status = None

        try:
            if not offline:
                password = get_imap_password(config)
                if password is None:
                    initial_status = (
                        "Error: IMAP password was not provided; set {} or "
                        "restart and enter it. Showing cached mail.".format(
                            config["password_env"]
                        )
                    )
                else:
                    client = ImapClient(
                        host=config["imap_host"],
                        port=config["imap_port"],
                        username=config["username"],
                        password=password,
                        mailbox=config["mailbox"],
                        timeout=config["socket_timeout"],
                    )
                    try:
                        initial_status = _connect_and_fetch(
                            config, cache, client
                        )
                    except (ImapError, CacheError) as exc:
                        initial_status = (
                            "Error: " + short_error_text(exc, 300)
                        )
            else:
                initial_status = "Offline mode"
        except KeyboardInterrupt:
            print("\npymail-lite: aborted", file=sys.stderr)
            return 130

        try:
            run_ui(
                cache=cache,
                client=client,
                mailbox=config["mailbox"],
                limit=config["fetch_limit"],
                mark_seen_on_open=config["mark_seen_on_open"],
                offline=offline,
                initial_status=initial_status,
            )
        except KeyboardInterrupt:
            print("\npymail-lite: interrupted", file=sys.stderr)
            return 130
        except (UiError, CacheError) as exc:
            print(
                "pymail-lite: " + short_error_text(exc, 500),
                file=sys.stderr,
            )
            return 2
        except Exception as exc:
            # Outside curses the terminal is already restored; still print a
            # short message rather than a stack trace.
            print(
                "pymail-lite: unexpected error: "
                + short_error_text(exc, 500),
                file=sys.stderr,
            )
            return 1
        return 0
    finally:
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        if cache is not None:
            cache.close()


if __name__ == "__main__":
    sys.exit(main())
