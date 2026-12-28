"""Tests for autoloop.detect, which only reads files."""

from __future__ import annotations

import json

import pytest

from autoloop.detect import (
    Command,
    find_lint_commands,
    find_test_commands,
    find_test_pattern,
    repo_from_url,
)


def _reader(files: dict[str, str]):
    return lambda path: files[path].encode() if path in files else None


def _tests(files: dict[str, str]) -> list[str]:
    return [command.command for command in find_test_commands(_reader(files))]


def _lints(files: dict[str, str]) -> list[str]:
    return [command.command for command in find_lint_commands(_reader(files))]


def _package(**scripts) -> dict[str, str]:
    return {"package.json": json.dumps({"scripts": scripts})}


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("https://github.com/example/fox.git", "example/fox"),
        ("https://github.com/example/fox/", "example/fox"),
        ("git@github.com:example/fox.git", "example/fox"),
        ("github-work:example/fox.js.git", "example/fox.js"),
        ("ssh://git@github.com/example/fox", "example/fox"),
        ("/srv/git/example/fox.git", None),
        ("../fox.git", None),
        ("https://github.com/fox", None),
        ("https://example.com/group/sub/fox.git", None),
    ],
)
def test_repo_from_url(url, repo):
    assert repo_from_url(url) == repo


# --- package.json ---


def test_npm_scripts():
    files = _package(test="vitest run", lint="eslint .")
    assert find_test_commands(_reader(files)) == [Command("npm test", "package.json")]
    assert _lints(files) == ["npm run lint"]


@pytest.mark.parametrize(
    ("lock_file", "test", "lint"),
    [
        ("pnpm-lock.yaml", "pnpm test", "pnpm lint"),
        ("yarn.lock", "yarn test", "yarn lint"),
        ("bun.lock", "bun run test", "bun run lint"),
        ("bun.lockb", "bun run test", "bun run lint"),
        ("package-lock.json", "npm test", "npm run lint"),
    ],
)
def test_js_runner_follows_the_lock_file(lock_file, test, lint):
    files = {**_package(test="jest", lint="eslint ."), lock_file: ""}
    assert (_tests(files), _lints(files)) == ([test], [lint])


def test_npm_placeholder_is_not_a_test_command():
    assert _tests(_package(test='echo "Error: no test specified" && exit 1')) == []


@pytest.mark.parametrize(
    "content", ["", "{oops", "[]", '{"scripts": []}', '{"scripts": {"test": 1}}']
)
def test_unusable_package_json(content):
    assert _tests({"package.json": content}) == []


# --- pyproject.toml ---


@pytest.mark.parametrize(
    ("pyproject", "command"),
    [
        ("[tool.pytest.ini_options]\n", "pytest"),
        ('[project]\ndependencies = ["pytest>=8"]\n', "pytest"),
        ('[project.optional-dependencies]\ntest = ["pytest-cov"]\n', "pytest"),
        ('[dependency-groups]\ndev = [{include-group = "x"}, "pytest"]\n', "pytest"),
        ('[tool.poetry.group.dev.dependencies]\npytest = "^8"\n', "pytest"),
    ],
)
def test_pytest_in_pyproject(pyproject, command):
    assert find_test_commands(_reader({"pyproject.toml": pyproject})) == [
        Command(command, "pyproject.toml")
    ]


@pytest.mark.parametrize(
    ("pyproject", "command"),
    [
        ("[tool.pytest.ini_options]\n", "uv run pytest"),
        ('[dependency-groups]\ndev = ["pytest"]\n', "uv run pytest"),
        ('[tool.uv]\ndev-dependencies = ["pytest"]\n', "uv run pytest"),
        # A plain `uv run` doesn't install these.
        ('[dependency-groups]\ntest = ["pytest"]\n', "uv run --group test pytest"),
        ('[project.optional-dependencies]\ntest = ["pytest"]\n', "uv run --extra test pytest"),
        (
            '[project.optional-dependencies]\nall = ["pytest"]\n[dependency-groups]\ndev = ["pytest"]\n',
            "uv run pytest",
        ),
    ],
)
def test_pytest_with_uv(pyproject, command):
    assert _tests({"pyproject.toml": pyproject, "uv.lock": ""}) == [command]


def test_pytest_with_poetry():
    files = {"pyproject.toml": "[tool.pytest]\n", "poetry.lock": ""}
    assert _tests(files) == ["poetry run pytest"]


@pytest.mark.parametrize("content", ["", "oops =", '[project]\ndependencies = ["requests"]\n'])
def test_pyproject_without_pytest(content):
    assert _tests({"pyproject.toml": content, "uv.lock": ""}) == []


def test_ruff_in_pyproject():
    files = {"pyproject.toml": '[tool.ruff]\n[dependency-groups]\ndev = ["ruff"]\n', "uv.lock": ""}
    assert _lints(files) == ["uv run ruff check"]


# --- Makefile, Cargo.toml and go.mod ---


@pytest.mark.parametrize(
    ("makefile", "found"),
    [
        ("test:\n\ttrue\n", True),
        ("test: build\n\ttrue\n", True),
        ("test::\n\ttrue\n", True),
        ("check test: build\n\ttrue\n", True),
        (".PHONY: test\n", False),
        ("test := pytest\n", False),
        ("test ::= pytest\n", False),
        ("tests:\n\ttrue\n", False),
        ("\techo test: x\n", False),
    ],
)
def test_make_target(makefile, found):
    assert _tests({"Makefile": makefile}) == (["make test"] if found else [])


def test_make_reads_only_the_first_makefile():
    assert _tests({"GNUmakefile": "all:\n", "Makefile": "test:\n"}) == []


def test_rust_and_go():
    assert _tests({"Cargo.toml": ""}) == ["cargo test"]
    assert _tests({"go.mod": ""}) == ["go test ./..."]


def test_every_candidate_is_returned():
    files = {**_package(test="jest"), "Makefile": "test:\n", "pyproject.toml": "[tool.pytest]\n"}
    assert _tests(files) == ["npm test", "pytest", "make test"]


# --- Test files ---


@pytest.mark.parametrize(
    ("command", "files", "expected"),
    [
        ("uv run pytest", ["tests/test_a.py", "a.py"], ("tests/*.py", 1)),
        ("pytest", ["fox/tests/test_a.py", "fox/tests/test_b.py"], ("*/tests/*.py", 2)),
        ("pytest", ["test_a.py", "fox/test_b.py"], ("*test_*.py", 2)),
        ("npm test", ["src/a/b.test.ts"], ("src/**/*.test.*", 1)),
        # `**/` needs a folder, so init's pattern misses src/a.test.ts.
        ("npm test", ["src/a.test.ts", "src/a/b.test.ts"], ("*.test.*", 2)),
        ("yarn test", ["src/a.spec.ts"], ("*.spec.*", 1)),
        # A whole folder only counts if no file is named like a test.
        ("npm test", ["test/a.test.js", "test/helper.js", "test/data.json"], ("*.test.*", 1)),
        ("npm test", ["test/a.js", "test/helper.js"], ("test/*", 2)),
        ("go test ./...", ["a.go", "a_test.go"], ("*_test.go", 1)),
        ("make test", ["fox/tests/test_a.py"], ("*/tests/*.py", 1)),
        # None yet: init's pattern, or the usual one for the tool.
        ("pytest", ["a.py"], ("tests/*.py", 0)),
        ("cargo test", [], ("tests/*.rs", 0)),
        ("./check.sh", ["a.sh"], ("", 0)),
        ("npm run build", ["src/a/b.test.ts"], ("", 0)),
    ],
)
def test_find_test_pattern(command, files, expected):
    assert find_test_pattern(command, files) == expected
