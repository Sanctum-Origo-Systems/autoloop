"""Every place in the source that deletes or resets something is known, with a reason (#748).

A new one belongs behind `unsaved_work`: use `prune.remove_worktree`, `reset_worktree_branch`,
`set_aside` or `stash_edits`. If it really can't lose anybody's work, add it here and say why.
"""

import ast
from pathlib import Path

import pytest

import autoloop

SOURCE = Path(autoloop.__file__).parent

COPY = "a copy that AutoLoop made for this command, in a temporary folder"
OWN = "a branch that this very command made"

ALLOWED = {
    ("prune.py", "remove_worktree", "git worktree remove"): "calls unsaved_work first",
    ("prune.py", "delete_branch", "git branch -D"): "callers check that the commits are elsewhere",
    ("implement_issue.py", "reset_worktree_branch", "git reset --hard"): "calls unsaved_work first",
    ("implement_issue.py", "reset_worktree_branch", "git clean"): "calls unsaved_work first",
    ("implement_issue.py", "mutation_gate", "git checkout --"): "puts the content back afterwards",
    ("implement_issue.py", "_drop_failed_branch", "git branch -D"): "has no commits of its own",
    ("edits.py", "stash_edits", "git checkout --"): "the files hold what git writes",
    ("edits.py", "save_leftovers", "git update-ref -d"): f"{OWN}, if it has no commit of its own",
    ("eval.py", "_publish_via_pr", "git branch -D"): f"merged, or {OWN}",
    ("eval.py", "_keep_local_commits", "git branch -D"): "another branch has the last commit",
    (
        "eval.py",
        "migrate_unpublished_snapshots",
        "git checkout --",
    ): "eval wrote it; a copy is kept",
    ("eval.py", "_restore_to_head", "git checkout --"): "the report that this command wrote",
    ("jev_report.py", "_publish_via_pr", "git branch -D"): OWN,
    ("doctor.py", "check_live_probe", "git worktree remove"): COPY,
    ("doctor.py", "check_live_probe", "git branch -D"): OWN,
    ("doctor.py", "check_live_probe", "rmtree"): COPY,
    ("mutation_copies.py", "_delete_tree", "rmtree"): COPY,
    ("mutation_copies.py", "remove_temporary_worktree", "git worktree remove"): COPY,
    ("repo_pr.py", "_clean_up", "git worktree remove"): COPY,
    ("repo_pr.py", "_clean_up", "git branch -D"): OWN,
    ("repo_pr.py", "_clean_up", "rmtree"): COPY,
    ("private_files.py", "put_back", "rmtree"): "its own copies, after the files are back",
    ("fix_pr.py", "_put_branch_back", "git checkout --force"): "goes back after a failed rebase",
}


def _is_text(node: ast.AST) -> bool:
    """True for a call whose strings are for people."""
    return isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("print", "PruneItem")


def _words(node: ast.AST) -> list[str]:
    """Return the string constants in *node*, in the order of the source, split at spaces."""
    if _is_text(node):
        return []
    if isinstance(node, ast.Constant):
        return node.value.split() if isinstance(node.value, str) else []
    return [word for child in ast.iter_child_nodes(node) for word in _words(child)]


def _follows(words: list[str], first: str, second: str) -> bool:
    return any(pair == (first, second) for pair in zip(words, words[1:], strict=False))


def _kinds(node: ast.AST) -> set[str]:
    """Return what the call or list *node* deletes."""
    kinds = set()
    if isinstance(node, ast.Call):
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name == "rmtree":
            kinds.add("rmtree")
    words = _words(node)
    if _follows(words, "worktree", "remove"):
        kinds.add("git worktree remove")
    if "branch" in words and {"-D", "-d", "--delete"} & {*words} and "push" not in words:
        kinds.add("git branch -D")
    if "reset" in words and {"--hard", "--merge", "--keep"} & {*words}:
        kinds.add("git reset --hard")
    if _follows(words, "git", "clean"):
        kinds.add("git clean")
    if "update-ref" in words and {"-d", "--delete"} & {*words}:
        kinds.add("git update-ref -d")
    if "checkout" in words and {"--", "--pathspec-from-file=-"} & {
        *words[words.index("checkout") :]
    }:
        kinds.add("git checkout --")
    if {"checkout", "switch"} & {*words} and {"--force", "-f", "--discard-changes"} & {*words}:
        kinds.add("git checkout --force")
    if _follows(words, "git", "restore"):
        kinds.add("git restore")
    if "stash" in words and {"drop", "clear"} & {*words}:
        kinds.add("git stash drop")
    return kinds


def find_deletes(tree: ast.Module) -> set[tuple[str, str]]:
    """Return (function, kind) for each command in *tree* that deletes or resets something."""
    found = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        # A command is a call, a list, or lists that are added up.
        if isinstance(node, ast.Call | ast.List | ast.Tuple | ast.BinOp):
            found.update((function, kind) for kind in _kinds(node))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "")
    return found


def _in_source() -> set[tuple[str, str, str]]:
    return {
        (path.relative_to(SOURCE).as_posix(), *entry)
        for path in SOURCE.rglob("*.py")
        for entry in find_deletes(ast.parse(path.read_text(encoding="utf-8")))
    }


def test_no_unknown_deletes():
    unknown = _in_source() - ALLOWED.keys()
    assert not unknown, f"{__doc__}\nNew: {sorted(unknown)}"


def test_the_list_has_no_old_entries():
    assert ALLOWED.keys() - _in_source() == set()


@pytest.mark.parametrize(
    "line",
    [
        'subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=repo)',
        'cmd = ["git", "worktree", "remove", str(path)]',
        '_git(["branch", "-D", branch], repo)',
        '_run(ctx, ["git", "branch"] + ["--delete", "--force", branch])',
        '_git(repo, "reset", "--hard")',
        'run_shell("git reset --hard && git clean -fdx")',
        '_run(["git", "clean", "-fd"])',
        'subprocess.run(["git", "checkout", "--", "."])',
        'subprocess.run(["git", "checkout", commit, "--"] + files)',
        '_git_output(repo, "checkout", "--force", branch)',
        '_run(["checkout", "--pathspec-from-file=-"], folder, input=names)',
        '_run(["git", "update-ref", "-d", ref])',
        '_run(["git", "restore", "."])',
        '_run(["git", "stash", "drop"])',
        "shutil.rmtree(folder)",
        "rmtree(folder, ignore_errors=True)",
    ],
)
def test_a_new_delete_is_found(line):
    found = find_deletes(ast.parse(f"def new(repo):\n    {line}\n"))
    assert found and {function for function, _ in found} == {"new"}


@pytest.mark.parametrize(
    "line",
    [
        '_run(["git", "push", "origin", "--delete", branch])',
        '_run(["git", "checkout", branch])',
        '_run(["git", "stash", "push"])',
        'print("Remove it with git worktree remove")',
    ],
)
def test_harmless_commands_are_not_found(line):
    assert find_deletes(ast.parse(line)) == set()
