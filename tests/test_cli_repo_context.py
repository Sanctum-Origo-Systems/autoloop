"""Tests that cli.py constructs and dispatches RepoContext to pipeline entry points."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.cli import main

pytestmark = pytest.mark.usefixtures("own_pr")


def _mock_ctx(repo_dir=None, data_dir=None):
    ctx = SimpleNamespace()
    ctx.repo_dir = repo_dir or Path("/fake/repo")
    ctx.data_dir = data_dir or Path("/fake/data")
    ctx.worktree_dir = ctx.data_dir / "worktrees"
    return ctx


def _cfg(**overrides):
    defaults = {
        "repo": "test-owner/test-repo",
        "triage_model": "sonnet",
        "project_dir": "",
        "implement_isolation": "off",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestCliPassesCtxToTriage:
    def test_triage_receives_ctx_as_first_arg(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "triage"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx) as mock_rc,
            patch("autoloop.triage_issues.main") as mock_triage,
        ):
            main()

        mock_rc.assert_called_once()
        mock_triage.assert_called_once()
        args, kwargs = mock_triage.call_args
        assert args[0] is mock_ctx

    def test_triage_ctx_has_correct_repo_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "triage"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx),
            patch("autoloop.triage_issues.main") as mock_triage,
        ):
            main()

        ctx_passed = mock_triage.call_args[0][0]
        assert ctx_passed.repo_dir == tmp_path


class TestCliPassesCtxToImplement:
    def test_implement_receives_ctx_as_first_arg(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "implement"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx),
            patch("autoloop.config.load_config", return_value=_cfg()),
            patch("autoloop.implement_issue.main") as mock_impl,
        ):
            main()

        mock_impl.assert_called_once()
        args, kwargs = mock_impl.call_args
        assert args[0] is mock_ctx


class TestCliPassesCtxToFixPr:
    def test_fix_pr_receives_ctx(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "fix-pr", "42"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx),
            patch("autoloop.config.load_config", return_value=_cfg()),
            patch(
                "autoloop.implement_issue.detect_active_claude_session",
                return_value=False,
            ),
            patch("autoloop.fix_pr.fix_pr", return_value=True) as mock_fix,
        ):
            main()

        mock_fix.assert_called_once()
        assert mock_fix.call_args[0][0] is mock_ctx


class TestCliPassesCtxToAutoCloseParent:
    def test_auto_close_parent_receives_ctx(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "auto-close-parent", "42"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx),
            patch("autoloop.config.load_config", return_value=_cfg()),
            patch(
                "autoloop.auto_close_parent.check_and_close_parent", return_value=None
            ) as mock_acp,
        ):
            main()

        mock_acp.assert_called_once()
        assert mock_acp.call_args[0][0] is mock_ctx


class TestCliPassesCtxToPrune:
    def test_prune_receives_ctx_and_cfg(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "prune"])
        mock_ctx = _mock_ctx(repo_dir=tmp_path)
        cfg = _cfg()

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx) as mock_rc,
            patch("autoloop.config.load_config", return_value=cfg),
            patch("autoloop.prune.main", return_value=0) as mock_prune,
            pytest.raises(SystemExit) as exc,
        ):
            main()

        assert exc.value.code == 0
        mock_rc.assert_called_once_with(repo_dir=Path.cwd())
        mock_prune.assert_called_once()
        args, _ = mock_prune.call_args
        assert args[0] is mock_ctx
        assert args[0].repo_dir == tmp_path
        assert args[1] is cfg

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [(["autoloop", "prune", "--dry-run"], True), (["autoloop", "prune"], False)],
    )
    def test_prune_dry_run_flag_dispatched(self, monkeypatch, tmp_path, argv, expected):
        monkeypatch.setattr("sys.argv", argv)
        mock_ctx = _mock_ctx(repo_dir=tmp_path)

        with (
            patch("autoloop.config.RepoContext", return_value=mock_ctx),
            patch("autoloop.config.load_config", return_value=_cfg()),
            patch("autoloop.prune.main", return_value=0) as mock_prune,
            pytest.raises(SystemExit),
        ):
            main()

        assert mock_prune.call_args.kwargs == {"dry_run": expected}


class TestConfigWithoutValidRepo:
    """Such a config must never reach gh or claude (#725)."""

    NOT_SET = 'repo is not set in autoloop.toml. Add repo = "owner/name", or run autoloop setup.\n'

    @pytest.fixture()
    def commands(self, monkeypatch, tmp_path):
        """Record every command that is started from a folder with an autoloop.toml."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
        started = []

        def record(cmd, *args, **kwargs):
            started.append(cmd)
            raise AssertionError(f"started {cmd}")

        monkeypatch.setattr("subprocess.run", record)
        monkeypatch.setattr("subprocess.Popen", record)
        return started

    @pytest.mark.parametrize(
        "argv",
        [
            ["triage"],
            ["implement"],
            ["status"],
            ["plan", "--from-spec", "spec.md"],
            ["fix-pr", "7"],
            ["review-pr", "7"],
            ["auto-close-parent", "7"],
            ["review-queue"],
            ["eval"],
            ["jev-report"],
            ["preflight"],
            ["prune"],
        ],
        ids=lambda argv: argv[0],
    )
    def test_command_stops_with_the_message(self, monkeypatch, tmp_path, capsys, commands, argv):
        (tmp_path / "autoloop.toml").write_text('verify_cmd = "true"\n')
        monkeypatch.setattr("sys.argv", ["autoloop", *argv])

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        assert capsys.readouterr() == ("", self.NOT_SET)
        assert commands == []

    @pytest.mark.parametrize("command", ["triage", "implement", "status"])
    @pytest.mark.parametrize("repo", ["", "fox", "über — fox/app"])
    def test_invalid_value_stops_the_command(
        self, monkeypatch, tmp_path, capsys, commands, command, repo
    ):
        (tmp_path / "autoloop.toml").write_text(f'repo = "{repo}"\n', encoding="utf-8")
        monkeypatch.setattr("sys.argv", ["autoloop", command])

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert err.count("\n") == 1
        assert repr(repo) in err if repo else err == self.NOT_SET
        assert commands == []

    @pytest.mark.parametrize("argv", [["version"], ["--version"], ["--help"], ["triage", "--help"]])
    def test_commands_that_need_no_repo_still_work(
        self, monkeypatch, tmp_path, capsys, commands, argv
    ):
        (tmp_path / "autoloop.toml").write_text('verify_cmd = "true"\n')
        monkeypatch.setattr("sys.argv", ["autoloop", *argv])
        try:
            main()
        except SystemExit as exc:
            assert exc.code == 0
        assert "autoloop" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("argv", "target"),
        [
            (["init", "--repo", "example/fox"], "autoloop.init.run_init"),
            (["setup"], "autoloop.setup_repo.run_setup"),
            (["upgrade"], "autoloop.upgrade.run_upgrade"),
        ],
        ids=["init", "setup", "upgrade"],
    )
    def test_setup_commands_still_start(self, monkeypatch, tmp_path, commands, argv, target):
        (tmp_path / "autoloop.toml").write_text('verify_cmd = "true"\n')
        monkeypatch.setattr("sys.argv", ["autoloop", *argv])
        with patch(target, return_value=0) as run:
            try:
                main()
            except SystemExit as exc:
                assert exc.code == 0
        run.assert_called_once()

    def test_triage_gets_the_config_that_was_checked(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.argv", ["autoloop", "triage"])
        cfg = _cfg()
        with (
            patch("autoloop.config.RepoContext", return_value=_mock_ctx(repo_dir=tmp_path)),
            patch("autoloop.config.load_config", return_value=cfg) as load,
            patch("autoloop.triage_issues.main") as triage,
        ):
            main()
        assert triage.call_args.kwargs["cfg"] is cfg
        load.assert_called_once()


class TestRepoContextUsesRepoDirNotCwd:
    def test_pipeline_uses_ctx_repo_dir_not_cwd(self, tmp_path, monkeypatch):
        """Verify ctx.repo_dir is used for file ops, not process cwd."""
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        monkeypatch.chdir(other_dir)

        from autoloop.implement_issue import acquire_lock, release_lock

        acquired = acquire_lock(repo_dir)
        assert acquired is True
        assert (repo_dir / ".autoloop.lock").exists()
        assert not (other_dir / ".autoloop.lock").exists()
        release_lock(repo_dir)
