# InnML

Write InnPRED profiles, market feeds, occupancy snapshots and training history as UTF-8 S-expressions. Python translates libstone's syntax tree to the same values InnPRED consumes from TOML and JSON. The supervisor and workers apply their usual domain validation.

## Build from the InnPRED root

The build expects `third_party/libstone/firestone/libdsl/LibDSL.hpp`, Python 3.11+ and a C++20 compiler. The reader was developed against libstone revision `de4e2401edde52450892424525fa23e0c65b2d9a`.

```sh
git submodule update --init --depth 1 -- third_party/libstone
make innml-backend
python -m innml examples/profile-offline.innml
python -m innpred --profile examples/profile-offline.innml --backtest
make test-innml
```

The test target requires pytest. To use a different checkout, pass `LIBSTONE_DIR=/path/to/libstone` to make. The Python package finds the reader via `INNML_READER`, then `innml-reader` on PATH, then `build/innml-reader` in a source checkout. For an installed package, put the built executable on PATH or set `INNML_READER` to its absolute path.

## Syntax

Each file contains one document. A profile contains named sections with the same field names and relative paths as TOML. The sections are source, forecast, schedule, paths, model and triggers. The other three kinds contain fields directly.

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

Use the `.innml` extension to select InnML for individual inputs. Reader limits are 1 MiB, 65,536 nodes and nesting depth 128. The standalone compiler prints JSON and checks language structure. Use InnPRED to exercise runtime input contracts. MCP edits serialize canonical literal values and replace the edited document, including its formatting and comments.
