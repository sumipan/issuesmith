"""Unit tests for ``_failed_ids``: only pytest summary entries are test IDs."""

from __future__ import annotations

from issuesmith.observe.main_health import _failed_ids


def test_captured_error_log_line_is_ignored():
    output = "ERROR    pkg.mod:mod.py:10 failure: job: X\nFAILED tests/a_test.py::test_one - AssertionError\n"
    assert _failed_ids(output) == ("tests/a_test.py::test_one",)


def test_error_summary_entry():
    assert _failed_ids("ERROR tests/b_test.py::test_two - RuntimeError") == ("tests/b_test.py::test_two",)


def test_collection_error_without_node():
    assert _failed_ids("ERROR tests/c_test.py") == ("tests/c_test.py",)


def test_single_space_log_shaped_line_is_ignored():
    assert _failed_ids("ERROR pkg.mod:mod.py:10 failure") == ()


def test_parametrized_id_with_space_and_duplicates():
    output = "FAILED tests/a_test.py::test_p[a b] - boom\nFAILED tests/a_test.py::test_p[a b] - boom\n"
    assert _failed_ids(output) == ("tests/a_test.py::test_p[a b]",)


def test_output_without_summary_lines():
    assert _failed_ids("collected 3 items\n3 passed\n") == ()
