"""Compile, check, or inspect the imports of an InnML document."""
import argparse
import json
from pathlib import Path
import sys

from . import InnMLError, compile_document


def _print_diagnostic(exc, document, mode):
    if isinstance(exc, InnMLError):
        diagnostic = exc.as_dict()
    else:
        diagnostic = {
            "code": "io_error" if isinstance(exc, OSError) else "invalid_document",
            "path": str(document.absolute()),
            "line": 1,
            "column": 1,
            "message": str(exc),
            "related": [],
        }
    if mode == "json":
        print(json.dumps(diagnostic, default=str), file=sys.stderr)
    else:
        print(
            "{path}:{line}:{column}: {code}: {message}".format(**diagnostic),
            file=sys.stderr,
        )
        for related in diagnostic["related"]:
            print(
                "  {path}:{line}:{column}: note: {message}".format(**related),
                file=sys.stderr,
            )


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m innml",
        description=__doc__,
        epilog="Passing only a document path is shorthand for 'compile DOCUMENT'.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("compile", "print the evaluated document as JSON"),
        ("check", "check the language and InnPRED domain constraints"),
        ("deps", "print module-import edges as JSON"),
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("document", type=Path)
        if name != "deps":
            command.add_argument("--diagnostics", choices=("text", "json"), default="text",
                                 help="format for document errors on stderr (default: text)")

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in ("compile", "check", "deps", "-h", "--help"):
        argv.insert(0, "compile")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            from .domain import check_document

            check_document(args.document)
            return 0

        compilation = compile_document(args.document)
        result = compilation.data if args.command == "compile" else [
            {"importer": str(importer), "imported": str(imported)}
            for importer, imported in compilation.dependencies
        ]
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        _print_diagnostic(exc, args.document, getattr(args, "diagnostics", "text"))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
