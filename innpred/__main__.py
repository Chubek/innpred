import argparse
from .config import load
from .runtime import run


def main():
    parser = argparse.ArgumentParser(description="Hourly comparable-property baseline price trace")
    parser.add_argument("--profile", required=True, help="TOML profile path")
    parser.add_argument("--once", action="store_true", help="one scrape/prediction cycle (cron mode)")
    args = parser.parse_args()
    try:
        return run(load(args.profile, once=args.once))
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"innpred: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
