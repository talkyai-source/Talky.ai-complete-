"""Project a private cohort from exact offer and cost files. No database writes."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.domain.services.appsumo.economics import project
from app.domain.services.appsumo.licenses import DealError
from scripts.appsumo_offer import _read


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--assumptions", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = project(_read(args.catalog, 512 * 1024), _read(args.assumptions, 512 * 1024))
    except DealError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except Exception:
        print('{"error":"cost_projection_unconfirmed"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
