"""Tests for autoloop.context: path#section resolution against context_paths."""

from pathlib import Path
from unittest.mock import patch

import pytest

from autoloop.context import ResolvedSection, extract_section, is_allowed_path, resolve_section

SPEC = """# Spec 01

Intro paragraph.

## Overview

Overview text about the widget.

## Admission

Admission rules: requests are queued.

### Admission limits

At most ten requests per tenant.

## Eviction

Eviction text about stale entries.
"""


@pytest.fixture()
def repo(tmp_path):
    specs = tmp_path / "docs" / "specs"
    specs.mkdir(parents=True)
    (specs / "01.md").write_text(SPEC)
    (specs / "notes.txt").write_text("## Admission\n\nnot markdown spec\n")
    (tmp_path / "docs" / "other.md").write_text("## Admission\n\nother doc\n")
    return tmp_path


# --- section extraction ---


def test_resolve_returns_only_named_section(repo):
    result = resolve_section("docs/specs/01.md#admission", ["docs/specs/01.md"], 4000, repo)
    assert result.warning == ""
    assert result.text.startswith("## Admission")
    assert "Admission rules: requests are queued." in result.text
    assert "At most ten requests per tenant." in result.text
    for other in ("Spec 01", "Intro paragraph", "Overview", "Eviction"):
        assert other not in result.text, other


def test_extract_section_last_section_runs_to_end():
    assert extract_section(SPEC, "eviction") == "## Eviction\n\nEviction text about stale entries."


def test_extract_section_matches_multiword_slug():
    text = extract_section(SPEC, "admission-limits")
    assert text == "### Admission limits\n\nAt most ten requests per tenant."


def test_extract_section_ignores_headings_in_code_fence():
    md = "## Setup\n\n```\n## Admission\n```\n\n## Admission\n\nreal body\n"
    assert extract_section(md, "admission") == "## Admission\n\nreal body"


def test_extract_section_missing_returns_none():
    assert extract_section(SPEC, "billing") is None


# --- missing section ---


def test_missing_section_warns_with_section_and_file(repo):
    result = resolve_section("docs/specs/01.md#billing", ["docs/specs/01.md"], 4000, repo)
    assert result.text == ""
    assert "billing" in result.warning
    assert "docs/specs/01.md" in result.warning


def test_missing_file_in_allowed_path_warns(repo):
    result = resolve_section("docs/specs/99.md#admission", ["docs/specs/*.md"], 4000, repo)
    assert result.text == ""
    assert "docs/specs/99.md" in result.warning


def test_reference_without_section_warns(repo):
    result = resolve_section("docs/specs/01.md", ["docs/specs/01.md"], 4000, repo)
    assert result.text == ""
    assert "no #section" in result.warning


# --- paths outside context_paths ---


@pytest.mark.parametrize(
    "ref",
    [
        "docs/other.md#admission",
        "../secret.md#admission",
        "docs/specs/../../../secret.md#admission",
        "docs/specs/../other.md#admission",
    ],
)
def test_path_outside_context_paths_warns_without_reading(repo, ref):
    (repo.parent / "secret.md").write_text("## Admission\n\nsecret\n")
    with patch.object(Path, "read_text", side_effect=AssertionError("file was read")):
        result = resolve_section(ref, ["docs/specs/*.md"], 4000, repo)
    assert result.text == ""
    assert "outside context_paths" in result.warning


def test_absolute_path_outside_repo_warns(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere") / "x.md"
    outside.write_text("## Admission\n\nsecret\n")
    result = resolve_section(f"{outside}#admission", ["**"], 4000, repo)
    assert result.text == ""
    assert "outside context_paths" in result.warning


# --- glob and directory entries ---


def test_glob_entry_permits_matching_file(repo):
    result = resolve_section("docs/specs/01.md#admission", ["docs/specs/*.md"], 4000, repo)
    assert result.warning == ""
    assert "Admission rules" in result.text


def test_glob_entry_rejects_non_matching_file(repo):
    result = resolve_section("docs/specs/notes.txt#admission", ["docs/specs/*.md"], 4000, repo)
    assert result.text == ""
    assert "outside context_paths" in result.warning


def test_is_allowed_path_glob_does_not_cross_directories():
    assert is_allowed_path("docs/specs/01.md", ["docs/specs/*.md"])
    assert not is_allowed_path("docs/specs/sub/01.md", ["docs/specs/*.md"])
    assert not is_allowed_path("docs/other.md", ["docs/specs/*.md"])


def test_is_allowed_path_directory_entry():
    assert is_allowed_path("docs/specs/sub/01.md", ["docs/specs/"])
    assert is_allowed_path("docs/specs/01.md", ["./docs/specs"])
    assert not is_allowed_path("docs/specsheet.md", ["docs/specs"])


def test_is_allowed_path_exact_entry():
    assert is_allowed_path("docs/specs/01.md", ["docs/specs/01.md"])
    assert not is_allowed_path("docs/specs/02.md", ["docs/specs/01.md"])


# --- truncation budget ---


def test_section_longer_than_budget_is_cut(repo):
    full = resolve_section("docs/specs/01.md#admission", ["docs/specs/"], 4000, repo).text
    result = resolve_section("docs/specs/01.md#admission", ["docs/specs/"], 20, repo)
    assert result.warning == ""
    assert len(full) > 20
    assert result.text == full[:20]


def test_section_within_budget_is_unchanged(repo):
    expected = extract_section(SPEC, "admission")
    result = resolve_section("docs/specs/01.md#admission", ["docs/specs/"], len(expected), repo)
    assert result.text == expected


# --- empty context_paths ---


@pytest.mark.parametrize(
    "ref", ["docs/specs/01.md#admission", "docs/other.md#admission", "../secret.md#x"]
)
def test_empty_context_paths_always_warns(repo, ref):
    with patch.object(Path, "read_text", side_effect=AssertionError("file was read")):
        result = resolve_section(ref, [], 4000, repo)
    assert isinstance(result, ResolvedSection)
    assert result.text == ""
    assert "context_paths is empty" in result.warning


def test_resolve_is_relative_to_repo_dir_not_cwd(repo, tmp_path_factory, monkeypatch):
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    result = resolve_section("docs/specs/01.md#eviction", ["docs/specs/*.md"], 4000, repo)
    assert "Eviction text" in result.text
