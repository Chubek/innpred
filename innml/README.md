# InnML

Write InnPRED profiles, market feeds, occupancy snapshots and training history as UTF-8 S-expressions. Python translates libstone's syntax tree to the same values InnPRED consumes from TOML and JSON. The supervisor and workers apply their usual domain validation.

Data documents and modules can `define` reusable values and `import` modules. Only modules can `export` bindings. Compilation resolves references to plain data before any InnPRED consumer sees them.

## Build from the InnPRED root

The build expects `third_party/libstone/firestone/libdsl/LibDSL.hpp`, Python 3.11+ and a C++20 compiler. The reader was developed against libstone revision `de4e2401edde52450892424525fa23e0c65b2d9a`.

```sh
git submodule update --init --depth 1 -- third_party/libstone
make innml-backend
python -m innml check examples/profile-offline.innml
python -m innml compile examples/innml/profile-offline.innml
python -m innpred --profile examples/innml/profile-offline.innml --backtest
make test-innml
```

The test target requires pytest. To use a different checkout, pass `LIBSTONE_DIR=/path/to/libstone` to make. The Python package finds the reader via `INNML_READER`, then `innml-reader` on PATH, then `build/innml-reader` in a source checkout.

To install the reader and package:

```sh
make install-innml-reader PREFIX=/path/to/prefix   # installs the native reader
make install                                       # installs the Python package
```

For an installed package, put the built executable on PATH or set `INNML_READER` to its absolute path. Rebuild old readers for this release's `INNML/2` protocol. A source distribution built after initializing the submodule includes the pinned libstone header and license; the pure-Python package still imports without a reader and reports an actionable error when a document is read.

## Command line

`python -m innml` compiles, checks or reports imports. Every command accepts one document path.

```sh
python -m innml compile PROFILE.innml                  # evaluated JSON on stdout
python -m innml PROFILE.innml                          # shorthand for compile
python -m innml check PROFILE.innml                    # language + InnPRED domain checks
python -m innml deps PROFILE.innml                     # JSON array of import edges
python -m innml check --diagnostics json PROFILE.innml # machine-readable stderr
```

- `compile` prints the fully evaluated document as JSON. For a module it prints the evaluated exports.
- `check` compiles and validates the document against the relevant InnPRED input contract without reading or writing operating state. It observes path existence where InnPRED's configuration requires it, but does not open or follow data inputs: check linked market, occupancy and history documents individually.
- `deps` prints `[{"importer": "/abs/path", "imported": "/abs/path"}, ...]` with absolute canonical paths, in first-encounter order, one entry per edge.
- `--diagnostics text` (the default) writes `path:line:column: code: message` to stderr, followed by indented `note:` lines for related locations.
- `--diagnostics json` writes one JSON object to stderr with `code`, `path`, `line`, `column`, `message` and `related`.

Successful commands exit `0`. Document, reader and I/O errors exit `2` and never write diagnostics to stdout.

Lines and display columns are 1-based; spans are zero-based, half-open UTF-8 byte ranges. A tab advances to the next 8-column stop, a Unicode code point counts as one column, and CRLF counts as one newline. Syntax errors use the reader's byte offset; semantic errors point at the failing form or value.

Diagnostic codes are stable snake_case. Language errors include `syntax_error`, `unknown_name`, `unexported_name`, `binding_cycle`, `import_cycle`, `wrong_kind` and the limit codes. Domain errors are `invalid_profile`, `invalid_occupancy`, `invalid_market` and `invalid_history`.

## Syntax

Each file contains one document. A profile contains named sections with the same field names and relative paths as TOML. The sections are source, forecast, schedule, paths, model and triggers. The other kinds contain fields directly.

```lisp
(occupancy (reservations 12) (occupied_rooms 17) (empty_rooms 8))
```

```lisp
(market (source (record (name "Example feed")))
        (properties (list)) (quotes (list)))
```

```lisp
(history (rows (list (record (date "2030-01-01") (actual_price 120)))))
```

Each field takes one value. Use `(list ...)` for ordered values and `(record (key value) ...)` for nested objects. Duplicate fields are errors. Bare atoms represent strings except JSON-style numbers, true, false and null. Double quotes preserve literal text, including numeric-looking identifiers. Strings support escaped quotes, backslashes, newlines, carriage returns and tabs. A semicolon starts a line comment. Duration forms such as `(minutes 30)` take a nonnegative integer and produce seconds. Units are seconds, minutes, hours and days.

### Definitions, imports and references

A declaration is recognized when it has the declaration arity. `(define name value)` binds a value, `(import "relative/path.innml" as alias)` loads a module and `(export name ...)` marks module exports. A quoted key always stays a legacy field, so `("define" value)` is data.

```lisp
; modules/site.innml
(module
  (define currency USD)
  (define property-type Hotel)
  (export currency property-type))
```

```lisp
(profile
  (import "modules/site.innml" as site)
  (define guest-counts (list 1 2 3 2))
  (source (provider file) (provider_file "market.innml")
          (property_type (ref site.property-type))
          (currency (ref site.currency)))
  (forecast (guest_counts (ref guest-counts)) (nights 4)))
```

- Names and aliases match `[A-Za-z_][A-Za-z0-9_-]*`. A qualified reference is `alias.name`.
- `(ref name)` is only a reference in value position. Bare atoms keep their literal meaning, so `currency` is the string `"currency"`.
- Imports are quoted paths relative to the importing file. Their roots must be modules. Canonical paths are cached per compilation, and dependency edges are unique and deterministic.
- A module exposes only its explicit exports; a module without `export` exposes nothing. Every definition is validated, including unused ones.
- Imported values are expanded and materialized before InnPRED sees them. Relative data-path strings keep their original spelling and are resolved by the consuming profile, not by the module.
- A document containing any `define` or `import` is composed and read-only through MCP. Literal documents remain editable; writes are still validated and atomic.

Definitions may refer forward: all bindings are collected before any value is evaluated, so `(define a (ref b))` may precede `(define b 1)`. A cycle among bindings reports `binding_cycle`; a cycle among imported files reports `import_cycle`. Both are language errors, not domain errors.

### Reserved names and legacy fields

The declaration prefix is deliberately narrow so old literal documents keep working. A bare `define`, `import` or `export` is a declaration only when its arity differs from a legacy single-value field:

```lisp
(history
  (define old.value)          ; legacy field named "define"
  (import "./plain.innml")    ; legacy field named "import"
  ("export" null))            ; quoted keys are always legacy data
```

`(define name value)` is a declaration, while `(define name)` is a legacy field outside a module. Inside a module the reserved names are always declarations, so `(define name)` is an `invalid_define` error. A malformed declaration in a profile body, such as `(profile (define name))`, is not a declaration at all and is reported as an unknown profile section. A document whose root form is not a known kind reports `wrong_kind`.

### Moving a profile

Import paths are resolved relative to the file that contains the `import`, not the current directory. Data paths such as `provider_file`, `occupancy_file` and `history_file` are resolved relative to the profile's own directory. Moving only the profile therefore breaks both its imports and its data paths. Move the whole directory together, or update the paths:

```sh
cp -R examples/innml /srv/innpred-profile
python -m innml check /srv/innpred-profile/profile-offline.innml
python -m innpred --profile /srv/innpred-profile/profile-offline.innml --backtest
```

## Examples

`examples/` keeps the original literal examples. `examples/innml/` is a self-contained offline profile that uses all four document kinds and a two-level module chain:

```text
examples/innml/
  profile-offline.innml
  market.innml
  occupancy.innml
  history.innml
  modules/profile-defaults.innml
  modules/site.innml
```

Run it without network access or credentials:

```sh
python -m innml check examples/innml/profile-offline.innml
python -m innml check examples/innml/market.innml
python -m innml check examples/innml/occupancy.innml
python -m innml check examples/innml/history.innml
python -m innpred --profile examples/innml/profile-offline.innml --backtest
```

The profile writes its runtime files under `examples/innml/`, so copy the directory before a run that should not modify the checkout.

`make offline-smoke-innml` checks all four sample inputs, runs one cycle in a temporary directory, and verifies the committed outputs.

## Python API

`innml.compile_document(path, expected=None)` returns the kind, evaluated `data`, resolved `dependencies`, whether the input is `composed`, and source `locations` indexed by field and list-item paths. `innml.domain.check_document` also validates the relevant InnPRED input contract. Both raise `innml.InnMLError` with a `span`, optional `related` locations, and an `as_dict()` representation for structured reporting.

Existing callers can still use `innml.load_document(path, expected)` to read one of the four data document kinds and `innml.dump_document(kind, data)` to serialize literal data. A dumped document is still subject to the reader's per-file limits when loaded again.

## Migrating TOML and JSON

1. Wrap a profile in `(profile ...)` and each top-level TOML table in a section form. Wrap arrays in `(list ...)` and objects in `(record (key value) ...)`.
2. Keep field names and relative path strings unchanged. Use `dump_document(kind, data)` to produce a canonical literal document from JSON data, then edit by hand if needed.
3. Replace repeated values with `(define name value)` and `(ref name)`, and shared values with module imports. A document becomes composed, and therefore read-only through MCP, as soon as it defines or imports anything.
4. Use `python -m innml check` for every input kind, then run `python -m innpred --profile ... --backtest` to exercise the runtime contracts.

Use the `.innml` extension to select InnML for individual runtime inputs. `check` validates document shape, not individual market or history rows; InnPRED's backtest applies its usual provenance and row filtering. MCP edits serialize canonical literal values and replace the edited document, including its formatting and comments.

## Limits

Each source file is limited to 1 MiB, 65,536 nodes and a nesting depth of 128. Compilation accepts regular files only and limits the import graph to 16 MiB total source, 128 files, 1,024 import statements and 32 import levels. Evaluation is bounded to 250,000 visits, a value and expression depth of 256, 128 active bindings and an 8 MiB expansion budget. Integers are limited to 4,096 bits.
