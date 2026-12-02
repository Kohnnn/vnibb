#!/usr/bin/env python
"""DNSE daily-bar import is contained until source-use authorization is recorded.

Usage:
  python scripts/import_dnse_daily.py --help

There is intentionally no import path that acquires data. This entrypoint exits
before importing ``vnibb``, database or HTTP modules, and it ignores arguments
that would otherwise start acquisition (``--symbols``, ``--start``, ``--end``).
``DNSE_ENABLED=true`` is not an override: #232 records DNSE's data-use rights as
unknown and #168 still requires recorded storage/public-serving permission.
"""

import json
import sys


def _refuse() -> int:
    print(json.dumps({
        "status": "refused",
        "reason": "dnse_authorization_missing",
        "error": "DNSE source-use authorization is not recorded; acquisition is unavailable",
    }), file=sys.stderr)
    return 2


def main() -> int:
    if sys.argv[1:] in (["--help"], ["-h"]):
        print(
            "DNSE acquisition is unavailable. No import is performed.\n"
            "Arguments such as --symbols, --start and --end cannot enable acquisition."
        )
        return 0
    return _refuse()


if __name__ == "__main__":
    raise SystemExit(main())
