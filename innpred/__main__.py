"""Command-line entry point for the InnPRED supervisor."""
from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path

from .config import load
from .util import load_dotenv


def main(argv: Sequence[str] | None = None) -> int:
    """Load operator configuration, then run the service or a single cycle."""
    parser = argparse.ArgumentParser(description="Comparable-property nightly price forecasts")
    try:
        load_dotenv(Path(".env"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        parser.exit(2, f"innpred: {exc}\n")
    parser.add_argument("--profile", default=os.environ.get("INNPRED_PROFILE"),
                        help="TOML profile path (defaults to INNPRED_PROFILE)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--backtest", action="store_true", help="evaluate historical rates and print JSON")
    mode.add_argument("--once", action="store_true", help="run one audited cycle and exit")
    args = parser.parse_args(argv)
    if not args.profile:
        parser.error("--profile is required when INNPRED_PROFILE is not set")
    try:
        config = load(args.profile, once=args.once)
        if args.backtest:
            from .forecast import backtest

            report = backtest(config)
            print(json.dumps(report, indent=2, allow_nan=False))
            return 0 if report["status"] == "ok" else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"innpred: {exc}\n")

    from .runtime import run

    return run(config)


if __name__ == "__main__":
    raise SystemExit(main())
