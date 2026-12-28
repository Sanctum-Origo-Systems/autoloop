"""Tests for adding an entry to a TOML list without disturbing the rest of the file."""

from __future__ import annotations

import tomllib

import pytest

from autoloop.upgrade_toml import add_to_toml_list


def _add(text: str) -> str:
    return add_to_toml_list(text, "labels", "external")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('labels = ["a", "b"]\n', 'labels = ["a", "b", "external"]\n'),
        ('labels = ["a", "b",]\n', 'labels = ["a", "b", "external",]\n'),
        ("labels = ['a']", "labels = ['a', 'external']"),
        ("labels = []\n", 'labels = ["external"]\n'),
        ("labels = [ ]\n", 'labels = ["external"]\n'),
        ("labels = [\n]\n", 'labels = [\n    "external",\n]\n'),
        ("labels = [\n  # none\n]\n", 'labels = [\n    "external",\n  # none\n]\n'),
        ('labels = [\n  "a",\n]\n', 'labels = [\n  "a",\n  "external",\n]\n'),
        ('labels = [\n\t"a"\n]\n', 'labels = [\n\t"a",\n\t"external"\n]\n'),
        ('labels = [\n  "a"]\n', 'labels = [\n  "a", "external"]\n'),
        ('labels = [\n  "a", "b",\n]\n', 'labels = [\n  "a", "b", "external",\n]\n'),
        ('labels = [\n  "a"  # ] x\n]\n', 'labels = [\n  "a",  # ] x\n  "external"\n]\n'),
        ('labels = [\n  "a",  # x\n]\n', 'labels = [\n  "a",  # x\n  "external",\n]\n'),
        ('labels = [\n  "a"\n  , "b"\n]\n', 'labels = [\n  "a"\n  , "b", "external"\n]\n'),
        ('labels = [\n  "a"\n  ,\n]\n', 'labels = [\n  "a", "external"\n  ,\n]\n'),
        ('labels = [\r\n  "a",\r\n]\r\n', 'labels = [\r\n  "a",\r\n  "external",\r\n]\r\n'),
        ('labels = [\r\n  "a"\r\n]\r\n', 'labels = [\r\n  "a",\r\n  "external"\r\n]\r\n'),
        ("labels = [\r\n]\r\n", 'labels = [\r\n    "external",\r\n]\r\n'),
        ('"labels" = ["a, ]\\""]\n', '"labels" = ["a, ]\\"", "external"]\n'),
        ('[t]\nlabels = ["a"]\n', None),
        ('labels = ["""a"""]\n', None),
        ("labels = [1]\n", None),
        ('labels = [["a"]]\n', None),
        ('labels = "a"\n', None),
        ("other = 1\n", None),
    ],
)
def test_add_to_toml_list(before, after):
    if after is None:
        with pytest.raises(ValueError, match="labels"):
            _add(before)
        return
    assert _add(before) == after
    assert tomllib.loads(after)["labels"] == [*tomllib.loads(before)["labels"], "external"]


def test_only_the_top_level_list_is_edited():
    text = (
        'note = """\nlabels = ["in a string"]\n"""\n'
        'labels = [\n    "ready",  # first\n    # Résumé — nicht ändern\n    "my-label",\n]\n'
        'x = 1\n\n[table]\nlabels = ["in a table"]\n'
    )
    new = '    "my-label",\n    "external",\n'
    assert _add(text) == text.replace('    "my-label",\n', new)


def test_invalid_toml_is_an_error():
    with pytest.raises(ValueError):
        _add("labels = [\n")
