"""Trusted offline example hook: relay market.json from the profile directory."""

import json
from pathlib import Path


def main() -> None:
    """Print the authorized provider JSON object, with no logging on stdout."""
    with Path("market.json").open(encoding="utf-8") as source:
        feed = json.load(source)
    print(json.dumps(feed))


if __name__ == "__main__":
    main()
