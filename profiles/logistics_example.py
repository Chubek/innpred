"""Trusted local hook: relay occupancy.json from the profile directory."""

import json
from pathlib import Path


def main() -> None:
    """Print one JSON occupancy object, with no logging on stdout."""
    with Path("occupancy.json").open(encoding="utf-8") as source:
        counts = json.load(source)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
