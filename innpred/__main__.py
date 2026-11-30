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
                        help="TOML or InnML profile path (defaults to INNPRED_PROFILE)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--backtest", action="store_true", help="evaluate historical rates and print JSON")
    mode.add_argument("--once", action="store_true", help="run one audited cycle and exit")
    mode.add_argument("--verify", action="store_true", help="check committed cycle outputs and print JSON")
    mode.add_argument("--repair", action="store_true", help="restore committed cycle outputs and print JSON")
    mode.add_argument("--verify-captures", action="store_true", help="inspect supplied sanitized captures offline and print JSON")
    args = parser.parse_args(argv)
    if not args.profile:
        parser.error("--profile is required when INNPRED_PROFILE is not set")
    try:
        config = load(args.profile, once=args.once)
        if args.verify_captures:
            from .captures import verify_captures

            report = verify_captures(config.compatibility_capture_dir)
        elif args.backtest:
            from .forecast import backtest

            report = backtest(config)
        elif args.verify or args.repair:
            from .commit import repair_cycle_commit, verify_cycle_commit

            report = repair_cycle_commit(config) if args.repair else verify_cycle_commit(config)
        else:
            from .runtime import run

            return run(config)
        print(json.dumps(report, indent=2, allow_nan=False))
        # A repair with no commit record has nothing to restore; verification
        # still treats a missing record as unverifiable.
        complete = report["status"] == "ok" or (args.repair and report["status"] == "missing")
        return 0 if complete else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"innpred: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
