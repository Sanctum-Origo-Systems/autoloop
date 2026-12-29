"""Protecting unsaved work must not get in the way of normal use (#748).

Clean worktrees are still removed, an issue can still be built again, and nothing piles up. Real git
repos with a local bare remote. Only gh, the agent and its reviewer are fakes.
"""

import shutil
import subprocess

import pytest

from autoloop import implement_issue
from autoloop.unfinished import get_unfinished_issue
from autoloop.unsaved import unsaved_work
from tests.test_failed_builds import BRANCH, ISSUE, _git
from tests.test_lost_work import WORK, _add_submodule, _build_with_pr, _publish, _write, make_world

__all__ = ["make_world"]


@pytest.fixture()
def world(make_world):
    return make_world("worktree")


@pytest.fixture()
def off(make_world):
    return make_world("off")


def _issue(number: int) -> dict:
    return {**ISSUE, "number": number}


def _build(world, number: int) -> bool:
    return implement_issue.implement_single_issue(_issue(number), ctx=world.ctx)


def _assert_can_be_built_again(world, folder) -> None:
    """The next build uses the same folder, and nobody is asked for help."""
    world.pr_states[BRANCH] = ["CLOSED"]
    world.gh_calls.clear()
    assert world.build() is True
    assert not any("needs-human" in call for call in world.gh_calls)
    assert [path.name for path in folder.parent.iterdir()] == [folder.name]


def _assert_is_removed(world, folder) -> None:
    world.pr_states[BRANCH] = ["MERGED"]
    world.pr_heads[BRANCH] = world.branches()[BRANCH]
    assert unsaved_work(folder) == []
    assert world.prune()[BRANCH].removed
    assert not folder.exists()


class TestSubmodules:
    """A submodule can have commits that no branch of its remote has."""

    @pytest.fixture()
    def source(self, world):
        _add_submodule(world)
        return world.repo.parent / "source"

    def _tag_outside_the_branches(self, source, *options) -> str:
        """Like a release branch that was deleted after the release."""
        start = _git(source, "branch", "--show-current")
        _git(source, "checkout", "-q", "-b", "release")
        _git(source, "commit", "-q", "--allow-empty", "-m", "release")
        _git(source, "tag", *options, "v1.0")
        commit = _git(source, "rev-parse", "HEAD")
        _git(source, "checkout", "-q", start)
        _git(source, "branch", "-q", "-D", "release")
        return commit

    def _pin(self, world, commit: str) -> None:
        """Let the default branch use *commit* of the submodule."""
        _git(world.repo, "submodule", "--quiet", "update", "--init")
        _git(world.repo / "sub", "fetch", "-q", "origin", commit)
        _git(world.repo / "sub", "checkout", "-q", commit)
        _git(world.repo, "commit", "-q", "-a", "-m", "pin the submodule")
        _publish(world)

    def _build(self, world, *options):
        folder = _build_with_pr(world, "MERGED")
        _git(folder, "submodule", "--quiet", "update", "--init", *options)
        return folder

    @pytest.mark.parametrize("options", [(), ("-a", "-m", "1.0")], ids=["light", "annotated"])
    @pytest.mark.parametrize("is_pinned", [False, True])
    def test_tag_of_the_remote(self, world, source, options, is_pinned):
        commit = self._tag_outside_the_branches(source, *options)
        if is_pinned:
            self._pin(world, commit)
        folder = self._build(world)
        assert _git(folder / "sub", "tag") == "v1.0"
        _assert_can_be_built_again(world, folder)
        _assert_is_removed(world, folder)

    def test_tag_of_the_remote_in_a_deinitialized_submodule(self, world, source):
        self._tag_outside_the_branches(source)
        folder = self._build(world)
        _git(folder, "submodule", "--quiet", "deinit", "sub")
        _assert_can_be_built_again(world, folder)
        _assert_is_removed(world, folder)

    def test_without_the_remote_a_tag_counts_but_the_issue_can_be_built(self, world, source):
        self._tag_outside_the_branches(source)
        folder = self._build(world)
        source.rename(source.with_name("moved"))
        assert unsaved_work(folder) == ["sub: commits that are not on its remote"]
        assert world.prune()[BRANCH].needs_review
        _assert_can_be_built_again(world, folder)

    @pytest.mark.parametrize("name", ["v1.0", "mine"])
    def test_local_tag_on_an_unpushed_commit(self, world, source, name):
        """Also if the remote has another commit under this name."""
        self._tag_outside_the_branches(source)
        folder = self._build(world)
        sub = folder / "sub"
        _git(sub, "checkout", "-q", "--detach")
        _write(sub / "mine.txt")
        _git(sub, "add", ".")
        _git(sub, "commit", "-q", "-m", "mine")
        _git(sub, "tag", "-f", name)
        _git(sub, "checkout", "-q", "--detach", "origin/HEAD")
        assert unsaved_work(folder) == ["sub: commits that are not on its remote"]
        assert world.prune()[BRANCH].needs_review
        # The next build resets the folder, but the submodule keeps its tags.
        _assert_can_be_built_again(world, folder)
        assert _git(sub, "show", f"{name}:mine.txt") == WORK.strip()

    def test_pinned_commit_that_no_branch_or_tag_has(self, world, source):
        commit = self._tag_outside_the_branches(source)
        self._pin(world, commit)
        _git(source, "tag", "-d", "v1.0")
        folder = self._build(world)
        assert _git(folder / "sub", "rev-parse", "HEAD") == commit
        _assert_can_be_built_again(world, folder)
        _assert_is_removed(world, folder)

    @pytest.mark.parametrize("depth", ["1", "2"])
    def test_shallow_submodule(self, world, source, depth):
        for name in ("b.txt", "c.txt"):
            world.commit(source, name)
        # `--depth` works only with a URL.
        _git(world.repo, "config", "-f", ".gitmodules", "submodule.sub.url", source.as_uri())
        _git(world.repo, "commit", "-q", "-a", "-m", "use a URL")
        _publish(world)
        _git(world.repo, "submodule", "--quiet", "sync")
        folder = self._build(world, "--depth", depth)
        assert _git(folder / "sub", "rev-parse", "--is-shallow-repository") == "true"
        _assert_can_be_built_again(world, folder)
        _assert_is_removed(world, folder)

    def test_default_branch_moved_on_to_another_commit(self, world, source):
        """The submodule is still at the old commit, and has a submodule of its own."""
        deep = source.with_name("deep")
        deep.mkdir()
        _git(deep, "init", "-q")
        world.commit(deep, "d.txt")
        _git(source, "submodule", "--quiet", "add", str(deep), "deep")
        _git(source, "commit", "-q", "-m", "a submodule")
        self._pin(world, self._tag_outside_the_branches(source))
        _git(source, "tag", "-d", "v1.0")
        folder = self._build(world, "--recursive")
        self._pin(world, world.commit(source, "newer.txt"))
        _assert_can_be_built_again(world, folder)

    @pytest.mark.parametrize("recurse", ["true", "false"])
    def test_pinned_commit_without_isolation(self, make_world, recurse):
        off = make_world("off")
        _add_submodule(off)
        source = off.repo.parent / "source"
        self._pin(off, self._tag_outside_the_branches(source))
        _git(source, "tag", "-d", "v1.0")
        _git(off.repo, "config", "submodule.recurse", recurse)
        for number in (1, 2):
            assert _build(off, number) is True
        assert _git(off.repo, "stash", "list") == ""


def test_shallow_clone(world, monkeypatch):
    world.commit(world.repo, "second.txt")
    _publish(world)
    clone = world.repo.with_name("shallow")
    _git(world.repo.parent, "clone", "-q", "--depth=1", world.origin.as_uri(), str(clone))
    monkeypatch.setattr(world, "repo", clone)
    monkeypatch.setattr(
        world, "ctx", type(world.ctx).for_data_dir(clone.with_name("data-2"), repo_dir=clone)
    )
    folder = _build_with_pr(world, "MERGED")
    assert _git(folder, "rev-parse", "--is-shallow-repository") == "true"
    _assert_can_be_built_again(world, folder)
    _assert_is_removed(world, folder)


class TestWorktreeInside:
    """Claude Code, for one, makes worktrees in `.claude/worktrees`."""

    def _add(self, world, folder):
        inside = folder / ".claude" / "worktrees" / "mine"
        _git(folder, "worktree", "add", "-q", "-b", "mine", str(inside), "main")
        return inside

    def test_clean(self, world):
        folder = _build_with_pr(world, "MERGED")
        self._add(world, folder)
        _assert_can_be_built_again(world, folder)
        _assert_is_removed(world, folder)
        assert "mine" in world.branches()

    @pytest.mark.parametrize("ignored", [False, True])
    @pytest.mark.parametrize("what", ["file", "commit"])
    def test_with_work(self, world, ignored, what):
        if ignored:
            (world.repo / ".git" / "info" / "exclude").write_text(".claude/\n")
        folder = _build_with_pr(world, "MERGED")
        inside = self._add(world, folder)
        if what == "commit":
            _git(inside, "checkout", "-q", "--detach")
        _write(inside / "notes.txt")
        if what == "commit":
            _git(inside, "add", ".")
            _git(inside, "commit", "-q", "-m", "mine")
        [work] = unsaved_work(folder)
        assert work.startswith(".claude/worktrees/mine: ")
        assert world.prune()[BRANCH].needs_review
        # A reset leaves it alone.
        _assert_can_be_built_again(world, folder)
        assert (inside / "notes.txt").read_text(encoding="utf-8") == WORK

    def test_without_isolation(self, off):
        inside = self._add(off, off.repo)
        _write(inside / "notes.txt")
        for number in (1, 2):
            assert _build(off, number) is True
        assert (inside / "notes.txt").exists() and _git(off.repo, "stash", "list") == ""


def _use_filter(world) -> None:
    """Like Git LFS: the repo has another content than the folder."""
    _git(world.repo, "config", "filter.case.clean", "tr a-z A-Z")
    _git(world.repo, "config", "filter.case.smudge", "tr A-Z a-z")
    _git(world.repo, "config", "filter.case.required", "true")
    (world.repo / ".gitattributes").write_text("*.bin filter=case\n")
    (world.repo / "a.bin").write_text("fox\n")


def _use_autocrlf(world) -> None:
    _git(world.repo, "config", "core.autocrlf", "true")
    (world.repo / "a.bin").write_bytes(b"one\r\ntwo\r\n")


def _use_autocrlf_with_other_line_ends(world) -> None:
    _use_autocrlf(world)
    (world.repo / "a.bin").write_bytes(b"one\ntwo\r\n")


def _never_clean(world) -> None:
    """Committed with CRLF before the attributes said `text`. Git lists it as changed for good."""
    (world.repo / "a.bin").write_bytes(b"one\r\ntwo\r\n")
    _git(world.repo, "add", "a.bin")
    _git(world.repo, "commit", "-q", "-m", "with CRLF")
    (world.repo / ".gitattributes").write_text("*.bin text\n")


def _committed_without_its_filter(world) -> None:
    """Like a large file that was committed without Git LFS, but with a filter for the test."""
    (world.repo / "a.bin").write_text("Fox\n")
    _git(world.repo, "add", "a.bin")
    _git(world.repo, "commit", "-q", "-m", "without the filter")
    _git(world.repo, "config", "filter.upper.clean", "tr a-z A-Z")
    _git(world.repo, "config", "filter.upper.smudge", "cat")
    (world.repo / ".gitattributes").write_text("*.bin filter=upper\n")


HAS_LFS = shutil.which("git-lfs") is not None


def _use_lfs(world) -> None:
    for name in ("clean", "smudge"):
        _git(world.repo, "config", f"filter.lfs.{name}", f"git-lfs {name} -- %f")
    _git(world.repo, "config", "filter.lfs.process", "git-lfs filter-process")
    _git(world.repo, "config", "filter.lfs.required", "true")
    (world.repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (world.repo / "a.bin").write_text("fox\n")


def _committed_without_lfs(world) -> None:
    (world.repo / "a.bin").write_text("fox\n")
    _git(world.repo, "add", "a.bin")
    _git(world.repo, "commit", "-q", "-m", "without LFS")
    _use_lfs(world)


CONVERSIONS = [
    _use_filter,
    _use_autocrlf,
    _use_autocrlf_with_other_line_ends,
]
NEVER_CLEAN = [_never_clean, _committed_without_its_filter]
if HAS_LFS:  # as on GitHub's runners
    CONVERSIONS.append(_use_lfs)
    NEVER_CLEAN.append(_committed_without_lfs)


@pytest.mark.parametrize("convert", CONVERSIONS + NEVER_CLEAN)
class TestConvertedFiles:
    def _set_up(self, world, convert) -> None:
        convert(world)
        if convert in NEVER_CLEAN:  # these have committed a.bin, in the wrong form
            _git(world.repo, "add", ".gitattributes")
        else:
            _git(world.repo, "add", ".")
        _git(world.repo, "commit", "-q", "-m", "convert")
        _publish(world)

    def _touch(self, folder) -> None:
        """Make git read the file again, as after a build that touched it."""
        (folder / "a.bin").write_bytes((folder / "a.bin").read_bytes())

    def _is_listed(self, folder) -> bool:
        return bool(_git(folder, "status", "--porcelain"))

    def test_with_isolation(self, world, convert):
        self._set_up(world, convert)
        world.leave_edits = self._touch
        folder = _build_with_pr(world, "MERGED")
        self._touch(folder)
        assert self._is_listed(folder) == (convert in NEVER_CLEAN)
        _assert_can_be_built_again(world, folder)
        assert not any("leftover" in name for name in world.branches())
        self._touch(folder)
        _assert_is_removed(world, folder)

    def test_without_isolation(self, off, convert, capsys):
        self._set_up(off, convert)
        off.leave_edits = self._touch
        for number in (1, 2, 3):
            self._touch(off.repo)
            assert _build(off, number) is True
        assert _git(off.repo, "stash", "list") == ""
        assert "uncommitted edits" not in capsys.readouterr().out
        assert not any("leftover" in name for name in off.branches())

    def test_a_real_edit_is_still_saved(self, off, convert):
        self._set_up(off, convert)
        with open(off.repo / "a.bin", "ab") as file:
            file.write(b"mine\n")
        edited = (off.repo / "a.bin").read_bytes()
        assert _build(off, 1) is True
        assert (off.repo / "a.bin").read_bytes() != edited
        # Git refuses to apply a stash to a file that it lists as changed for good.
        assert "mine" in _git(off.repo, "cat-file", "--filters", "refs/stash:a.bin").lower()


class TestFileThatEveryBuildChanges:
    """For example a lock file, or a report that isn't ignored."""

    @pytest.fixture(params=["worktree", "off"])
    def world(self, request, make_world):
        world = make_world(request.param)
        world.builds_left = 0

        def leave(folder):
            world.builds_left += 1
            (folder / "README.md").write_text(f"build {world.builds_left}\n")
            (folder / "report.txt").write_text(f"build {world.builds_left}\n")

        world.leave_edits = leave
        return world

    def test_a_persons_edits_are_not_mixed_up_with_them(self, make_world, world, capsys):
        if world.cfg.implement_isolation == "worktree":
            pytest.skip("a build doesn't touch the person's checkout")
        _write(world.repo / "README.md")
        out = []
        for number in (1, 2, 3):
            assert _build(world, number) is True
            out.append(capsys.readouterr().out)

        assert ["in this checkout are in stash" in text for text in out] == [True, False, False]
        assert len(_git(world.repo, "stash", "list").splitlines()) == 1
        [command] = [line for line in out[0].splitlines() if "git stash apply" in line]
        command = command.split("with: ")[1]
        for name in ("one", "two"):  # the person stashes something else
            (world.repo / "README.md").write_text(name)
            _git(world.repo, "stash", "push", "-q")
        subprocess.run(command.split(), cwd=world.repo, check=True, capture_output=True)
        assert (world.repo / "README.md").read_text(encoding="utf-8") == WORK

    def test_they_go_when_the_issues_are_closed(self, world):
        for number in (1, 2, 3):
            assert _build(world, number) is True
        leftovers = [name for name in world.branches() if "-leftover-" in name]
        assert len(leftovers) == 3
        for name in leftovers:
            number = int(name.split("/")[1].split("-")[0])
            assert _git(world.repo, "show", f"{name}:README.md") == f"build {number}"
            assert _git(world.repo, "show", f"{name}:report.txt") == f"build {number}"
            assert get_unfinished_issue(name, world.repo) == number
        assert _git(world.repo, "status", "--porcelain") == ""

        # The PRs have only the builds' own commits, so their branches go at once.
        world.pr_states = {name: ["MERGED"] for name in world.pr_states}
        world.issue_state = "CLOSED"
        world.prune()
        assert sorted(world.branches()) == sorted(leftovers)
        assert not [path for path in world.ctx.worktree_dir.glob("autoloop/*")]
        for name in leftovers:
            world.age_branch(name, 31)
        world.prune()
        assert world.branches() == {}

    def test_what_cannot_be_saved_stays(self, world):
        def leave(folder):
            (folder / "README.md").write_text("mine\n")
            (folder / "inner").mkdir()
            _git(folder / "inner", "init", "-q")

        world.leave_edits = leave
        if world.cfg.implement_isolation == "off":
            pytest.skip("a repo inside stays in a person's checkout, and isn't in the way")
        assert world.build() is True
        folder = world.ctx.worktree_dir / BRANCH
        assert (folder / "README.md").read_text() == "mine\n"
        assert _git(folder, "branch", "--show-current") == BRANCH
        assert list(world.branches()) == [BRANCH]
