"""Language, module, evaluator and diagnostic contracts for InnML."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from innml import (Compilation, InnMLError, Node, Span, compile_document,
                   dump_document, load_document)

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()), reason="build make innml-backend first")


def write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def diagnostic(path: Path, expected=None) -> InnMLError:
    with pytest.raises(InnMLError) as caught:
        compile_document(path, expected)
    return caught.value


def module(tmp_path: Path, name: str, body: str) -> Path:
    return write(tmp_path, name, f"(module {body})")


def test_legacy_single_value_declaration_names_are_fields(tmp_path):
    path = write(tmp_path, "legacy.innml", '(history (define 1) (import 2) ("export" 3))')
    compilation = compile_document(path)
    assert compilation.data == {"define": 1, "import": 2, "export": 3}
    assert compilation.composed is False
    assert load_document(path) == compilation.data


def test_quoted_declaration_names_always_use_legacy_field_rules(tmp_path):
    path = write(tmp_path, "quoted.innml", '(history ("define" 1 2))')
    error = diagnostic(path)
    assert error.code == "field_arity"
    assert "history.define" in error.message


def test_declarations_precede_fields_and_late_declarations_fail(tmp_path):
    path = write(tmp_path, "late.innml", "(history (rows (list)) (define x 1) (rows (list)))")
    error = diagnostic(path)
    assert error.code == "late_declaration"
    assert error.span.line == 1


def test_define_ref_list_record_and_duration(tmp_path):
    path = write(tmp_path, "values.innml", """
(history
  (define n 2)
  (define row (record (a (ref n)) (b (list (ref n) 3))))
  (rows (list (ref row) (minutes (ref n)))))
""")
    assert compile_document(path).data == {
        "rows": [{"a": 2, "b": [2, 3]}, 120],
    }


def test_profile_declarations_and_original_path_spelling(tmp_path):
    path = write(tmp_path, "profile.innml", """
(profile
  (define nights 3)
  (source (provider_file "../feed.json"))
  (forecast (nights (ref nights))))
""")
    compilation = compile_document(path, "profile")
    assert compilation.data == {
        "source": {"provider_file": "../feed.json"},
        "forecast": {"nights": 3},
    }
    assert compilation.composed is True


@pytest.mark.parametrize("source,code", [
    ("(history (rows (ref missing)))", "unknown_name"),
    ("(history (rows (ref alias.name)))", "unknown_alias"),
    ('(history (rows (ref "name")))', "invalid_ref"),
    ("(history (rows (ref a b)))", "invalid_ref"),
    ("(history (rows (ref a.b.c)))", "invalid_ref"),
])
def test_reference_diagnostics(tmp_path, source, code):
    assert diagnostic(write(tmp_path, "ref.innml", source)).code == code


def test_binding_cycle_and_unused_definition_validation(tmp_path):
    cycle = write(tmp_path, "cycle.innml",
                  "(history (define a (ref b)) (define b (ref a)) (rows (list)))")
    error = diagnostic(cycle)
    assert error.code == "binding_cycle"
    assert error.related

    unused = write(tmp_path, "unused.innml",
                   "(history (define unused (ref nowhere)) (rows (list)))")
    assert diagnostic(unused).code == "unknown_name"


def test_long_binding_cycle_hits_a_resource_diagnostic_not_recursion(tmp_path):
    count = 300
    lines = ["(history"]
    for index in range(count):
        lines.append(f"  (define x{index} (ref x{(index + 1) % count}))")
    lines.append("  (rows (list)))")
    path = write(tmp_path, "long-cycle.innml", "\n".join(lines))
    assert diagnostic(path).code == "value_depth"


def test_duplicate_binding_and_bad_names(tmp_path):
    duplicate = write(tmp_path, "duplicate.innml",
                      "(history (define x 1) (define x 2) (rows (list)))")
    error = diagnostic(duplicate)
    assert error.code == "duplicate_binding"
    assert error.related

    bad = write(tmp_path, "badname.innml", "(history (define bad.name 1) (rows (list)))")
    assert diagnostic(bad).code == "invalid_name"


def test_module_exports_are_explicit_and_evaluated(tmp_path):
    path = module(tmp_path, "base.innml",
                  "(define x 1) (define y (list (ref x) 2)) (export x y)")
    compilation = compile_document(path, "module")
    assert compilation.kind == "module"
    assert compilation.data == {"x": 1, "y": [1, 2]}
    assert compilation.composed is True

    empty = module(tmp_path, "empty.innml", "(define private 1)")
    assert compile_document(empty, "module").data == {}


def test_module_private_and_missing_exports_have_distinct_codes(tmp_path):
    module(tmp_path, "base.innml", "(define hidden 1) (define shown 2) (export shown)")
    private = write(tmp_path, "private.innml",
                    '(history (import "base.innml" as b) (rows (list (ref b.hidden))))')
    error = diagnostic(private)
    assert error.code == "unexported_name"
    assert error.related

    missing = write(tmp_path, "missing.innml",
                    '(history (import "base.innml" as b) (rows (list (ref b.nope))))')
    assert diagnostic(missing).code == "unknown_export"


def test_module_rejects_data_fields_and_export_outside_module(tmp_path):
    assert diagnostic(module(tmp_path, "bad.innml", "(x 1)")).code == "module_form"
    assert diagnostic(write(tmp_path, "outside.innml",
                            "(history (export a b))")).code == "export_outside_module"


def test_repeated_export_forms_are_allowed_but_names_are_unique(tmp_path):
    path = module(tmp_path, "exports.innml",
                  "(define a 1) (define b 2) (export a) (export b)")
    assert compile_document(path, "module").data == {"a": 1, "b": 2}
    duplicate = module(tmp_path, "duplicate.innml",
                       "(define a 1) (export a) (export a)")
    assert diagnostic(duplicate).code == "duplicate_export"
    unknown = module(tmp_path, "unknown.innml", "(export missing)")
    assert diagnostic(unknown).code == "unknown_export"


def test_import_diamond_has_unique_deterministic_edges(tmp_path):
    module(tmp_path, "d.innml", "(define v 4) (export v)")
    module(tmp_path, "b.innml",
           '(import "d.innml" as d) (define x (ref d.v)) (export x)')
    module(tmp_path, "c.innml",
           '(import "d.innml" as d) (define y (ref d.v)) (export y)')
    root = module(tmp_path, "a.innml",
                  '(import "b.innml" as b) (import "c.innml" as c) '
                  "(define z (list (ref b.x) (ref c.y))) (export z)")
    compilation = compile_document(root)
    assert compilation.data == {"z": [4, 4]}
    expected = [
        (root.resolve(), (tmp_path / "b.innml").resolve()),
        ((tmp_path / "b.innml").resolve(), (tmp_path / "d.innml").resolve()),
        (root.resolve(), (tmp_path / "c.innml").resolve()),
        ((tmp_path / "c.innml").resolve(), (tmp_path / "d.innml").resolve()),
    ]
    assert list(compilation.dependencies) == expected
    assert len(set(compilation.dependencies)) == len(compilation.dependencies)
    assert all(a.is_absolute() and b.is_absolute() for a, b in compilation.dependencies)


def test_aliases_are_explicit_and_duplicate_alias_is_diagnosed(tmp_path):
    module(tmp_path, "base.innml", "(define x 2) (export x)")
    path = write(tmp_path, "aliases.innml",
                 '(history (define m 5) (import "base.innml" as m) '
                 "(rows (list (ref m) (ref m.x))))")
    assert compile_document(path).data == {"rows": [5, 2]}

    duplicate = write(tmp_path, "duplicate.innml",
                      '(history (import "base.innml" as m) '
                      '(import "base.innml" as m) (rows (list)))')
    error = diagnostic(duplicate)
    assert error.code == "duplicate_alias"
    assert error.related


def test_imported_root_must_be_a_module(tmp_path):
    write(tmp_path, "data.innml", "(history (rows (list)))")
    path = write(tmp_path, "root.innml",
                 '(history (import "data.innml" as d) (rows (list (ref d.rows))))')
    error = diagnostic(path)
    assert error.code == "wrong_kind"
    assert "module" in error.message


@pytest.mark.parametrize("source,code", [
    ('(history (import "m.innml" as) (rows (list)))', "invalid_import"),
    ('(history (import m.innml as m) (rows (list)))', "invalid_import"),
    ('(history (import "m.innml" "m") (rows (list)))', "invalid_import"),
    ('(history (import "/absolute.innml" as m) (rows (list)))', "invalid_import_path"),
    ('(history (import "" as m) (rows (list)))', "invalid_import_path"),
])
def test_invalid_import_forms(tmp_path, source, code):
    assert diagnostic(write(tmp_path, "import.innml", source)).code == code


def test_import_cycle_and_self_import(tmp_path):
    write(tmp_path, "a.innml",
          '(module (import "b.innml" as b) (define x 1) (export x))')
    write(tmp_path, "b.innml",
          '(module (import "a.innml" as a) (define y 1) (export y))')
    assert diagnostic(tmp_path / "a.innml").code == "import_cycle"
    self_import = module(tmp_path, "self.innml",
                         '(import "self.innml" as s) (define x 1) (export x)')
    assert diagnostic(self_import).code == "import_cycle"


def test_import_depth_is_bounded(tmp_path):
    for index in range(40):
        following = f'(import "m{index + 1}.innml" as n) ' if index < 39 else ""
        module(tmp_path, f"m{index}.innml", f"{following}(define x {index}) (export x)")
    assert diagnostic(tmp_path / "m0.innml").code == "import_depth"


def test_symlinked_imports_share_one_canonical_edge(tmp_path):
    base = module(tmp_path, "base.innml", "(define v 3) (export v)")
    link = tmp_path / "link.innml"
    link.symlink_to(base)
    root = write(tmp_path, "root.innml",
                 '(history (import "base.innml" as a) (import "link.innml" as b) '
                 "(rows (list (ref a.v) (ref b.v))))")
    compilation = compile_document(root)
    assert compilation.data == {"rows": [3, 3]}
    assert compilation.dependencies == ((root.resolve(), base.resolve()),)


def test_edits_between_invocations_are_seen(tmp_path):
    module(tmp_path, "base.innml", "(define v 1) (export v)")
    root = write(tmp_path, "root.innml",
                 '(history (import "base.innml" as b) (rows (list (ref b.v))))')
    assert compile_document(root).data == {"rows": [1]}
    module(tmp_path, "base.innml", "(define v 2) (export v)")
    assert compile_document(root).data == {"rows": [2]}


def test_canonical_identity_and_locations(tmp_path):
    module(tmp_path, "base.innml", "(define v 7) (export v)")
    root = write(tmp_path, "root.innml", """
(history
  (import "base.innml" as b)
  (rows (list (ref b.v))))
""")
    compilation = compile_document(root)
    assert compilation.locations[()].path == root.resolve()
    assert compilation.locations[()].line == 2
    assert compilation.locations[("rows",)].path == root.resolve()
    assert compilation.locations[("rows", 0)].path == root.resolve()
    assert compilation.locations[("rows", 0)].line == 4
    assert compilation.locations[("rows", 0)].column == 15


def test_deep_binding_chain_is_bounded_work_not_recursion(tmp_path):
    lines = ["(history"]
    for index in range(2000):
        value = "1" if index == 0 else f"(ref x{index - 1})"
        lines.append(f"  (define x{index} {value})")
    lines.append("  (rows (list (ref x1999))))")
    path = write(tmp_path, "chain.innml", "\n".join(lines))
    assert compile_document(path).data == {"rows": [1]}


def test_nested_forms_across_forward_bindings_are_bounded(tmp_path):
    forms = [f"(define n{i} " + "(list " * 30 + f"(ref n{i + 1})" + ")" * 31
             for i in range(45)]
    path = module(tmp_path, "mixed.innml", " ".join([*forms, "(define n45 1)", "(export n0)"]))
    assert diagnostic(path).code == "value_depth"


def test_exponential_values_fail_before_materialization(tmp_path):
    lines = ["(history"]
    for index in range(40):
        value = "(list 1)" if index == 0 else (
            f"(list (ref x{index - 1}) (ref x{index - 1}))")
        lines.append(f"  (define x{index} {value})")
    lines.append("  (rows (list (ref x39))))")
    path = write(tmp_path, "exponential.innml", "\n".join(lines))
    error = diagnostic(path)
    assert error.code == "expansion_limit"


def test_huge_integers_and_derived_durations_stay_diagnosable(tmp_path):
    huge = write(tmp_path, "huge.innml",
                 "(history (rows (list " + "9" * 2000 + ")))")
    assert diagnostic(huge).code == "number_limit"
    duration = write(tmp_path, "duration.innml",
                     "(history (rows (list (days " + "9" * 2000 + "))))")
    assert diagnostic(duration).code == "number_limit"


def test_non_regular_import_cannot_block(tmp_path):
    fifo = tmp_path / "fifo.innml"
    os.mkfifo(fifo)
    root = write(tmp_path, "root.innml",
                 '(history (import "fifo.innml" as f) (rows (list)))')
    error = diagnostic(root)
    assert error.code == "import_io"
    assert "regular file" in error.message


def test_import_chain_is_reported_in_related(tmp_path):
    module(tmp_path, "bad.innml", "(define x (ref missing)) (export x)")
    module(tmp_path, "mid.innml",
           '(import "bad.innml" as b) (define y (ref b.x)) (export y)')
    root = write(tmp_path, "root.innml",
                 '(history (import "mid.innml" as m) (rows (list (ref m.y))))')
    error = diagnostic(root)
    assert error.code == "unknown_name"
    assert [span.path for _, span in error.related] == [
        (tmp_path / "mid.innml").resolve(),
        root.resolve(),
    ]


def test_wrong_kind_load_document_rejects_module_and_diagnostics_shape(tmp_path):
    module(tmp_path, "base.innml", "(define v 1) (export v)")
    with pytest.raises(InnMLError) as caught:
        load_document(tmp_path / "base.innml")
    error = caught.value
    assert error.code == "wrong_kind"
    payload = error.as_dict()
    assert set(payload) == {"code", "path", "line", "column", "message", "related"}
    assert str(error).startswith(f"{tmp_path / 'base.innml'}:1:2: wrong_kind: ")

    history = write(tmp_path, "history.innml", "(history (rows (list)))")
    assert diagnostic(history, "market").code == "wrong_kind"


def test_compilation_shape_and_dump_document_unchanged(tmp_path):
    path = write(tmp_path, "plain.innml", "(history (rows (list)))")
    compilation = compile_document(path)
    assert isinstance(compilation, Compilation)
    assert (compilation.kind, compilation.data, compilation.composed) == (
        "history", {"rows": []}, False)
    assert compilation.dependencies == ()
    assert isinstance(compilation.locations[()], Span)
    assert isinstance(Node("atom", "x", compilation.locations[()]), Node)
    data = {'weird "key': [True, 2, "2", {}, None, 'a\nb\\c', "تهران", ""]}
    literal = write(tmp_path, "literal.innml", dump_document("history", data))
    assert load_document(literal, "history") == data
    assert json.loads(json.dumps(compilation.data)) == {"rows": []}
