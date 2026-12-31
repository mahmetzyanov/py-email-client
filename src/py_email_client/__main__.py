"""Allow ``python -m py_email_client`` and ``uv run python -m py_email_client``."""

import sys

from .main import main


if __name__ == "__main__":
    sys.exit(main())
