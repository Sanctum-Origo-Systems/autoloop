"""Tests for autoloop.shell: shell commands whose whole process group dies on timeout."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from autoloop import shell
from autoloop.shell import run_shell

TIMEOUT = 2


class TestRunShell:
    def test_returns_exit_code_and_captured_output(self, tmp_path):
        result = run_shell(
            "echo out; echo err >&2; exit 3",
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=TIMEOUT,
        )
        assert result.returncode == 3
        assert result.stdout == "out\n"
        assert result.stderr == "err\n"
        assert result.args == "echo out; echo err >&2; exit 3"

    def test_runs_in_cwd_with_env(self, tmp_path):
        result = run_shell(
            'pwd; echo "$PROBE_VAR"',
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={"PROBE_VAR": "probe-value", "PATH": "/usr/bin:/bin"},
            timeout=TIMEOUT,
        )
        assert result.stdout.split() == [str(tmp_path), "probe-value"]

    def test_runs_in_own_session(self, tmp_path):
        with patch("autoloop.shell.subprocess.Popen", wraps=subprocess.Popen) as popen:
            run_shell("true", cwd=tmp_path, timeout=TIMEOUT)
        assert popen.call_args.kwargs["start_new_session"] is True
        assert popen.call_args.kwargs["shell"] is True


class TestTimeoutKillsGroup:
    @pytest.mark.parametrize(
        "flags",
        [(), ("grandchild",), ("nosigterm",), ("grandchild", "nosigterm")],
        ids=["child", "grandchild", "ignores-sigterm", "grandchild-ignores-sigterm"],
    )
    def test_no_process_survives_timeout(self, orphan_probe, tmp_path, flags):
        with pytest.raises(subprocess.TimeoutExpired):
            run_shell(orphan_probe.command(*flags), cwd=tmp_path, timeout=TIMEOUT)
        assert len(orphan_probe.pids()) == 1 + ("grandchild" in flags)
        assert orphan_probe.alive() == []

    def test_captured_output_survives_timeout(self, orphan_probe, tmp_path):
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_shell(
                f"echo started; {orphan_probe.command()}",
                capture_output=True,
                cwd=tmp_path,
                timeout=TIMEOUT,
            )
        assert excinfo.value.stdout == b"started\n"
        assert orphan_probe.alive() == []

    def test_keyboard_interrupt_kills_group_and_propagates(
        self, orphan_probe, tmp_path, monkeypatch
    ):
        def interrupted(self, input=None, timeout=None):
            orphan_probe.wait_started()
            raise KeyboardInterrupt

        monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run_shell(orphan_probe.command("grandchild"), cwd=tmp_path, timeout=30)
        assert orphan_probe.alive() == []


class TestKillGroup:
    def test_ignores_group_that_already_exited(self, tmp_path):
        proc = subprocess.Popen("true", shell=True, start_new_session=True, cwd=tmp_path)
        proc.wait()
        shell._kill_group(proc)
