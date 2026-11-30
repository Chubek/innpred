"""Print the data represented by an InnML document."""
import argparse
import json
from . import load_document


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(load_document(args.document), indent=2, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"innml: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
