"""Tests for autoloop.shell: commands whose process group dies on timeout, memory limit or stop."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from autoloop import shell
from autoloop.shell import CommandStopped, MemoryLimitExceeded, run_shell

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


# Hard caps on every allocating child, so a broken limit fails the test, not the machine.
CHILD_MAX_MB = 300
CHILD_MAX_SECONDS = 20
# Far longer than any child lives, so it can't be what stops one.
LONG_TIMEOUT = 60

_ALLOC_SCRIPT = """\
import sys, time
max_mb, seconds = int(sys.argv[1]), float(sys.argv[2])
end = time.monotonic() + seconds
blocks = []
while time.monotonic() < end:
    if (len(blocks) + 1) * 10 <= max_mb:
        blocks.append(b"x" * (10 << 20))
    time.sleep(0.02)
"""


def _alloc_command(max_mb: int = CHILD_MAX_MB, seconds: float = CHILD_MAX_SECONDS) -> str:
    """A child that allocates 10 MB at a time up to `max_mb` and exits after `seconds`."""
    assert max_mb <= CHILD_MAX_MB and seconds <= CHILD_MAX_SECONDS
    return shlex.join([sys.executable, "-c", _ALLOC_SCRIPT, str(max_mb), str(seconds)])


@pytest.fixture(autouse=True)
def reset_memory_warning(monkeypatch):
    monkeypatch.setattr(shell, "_memory_warning_shown", False)


@pytest.fixture()
def fake_ps(tmp_path, monkeypatch):
    """Replace the `ps` that run_shell() finds with a shell script, or remove it (None).

    Returns the unmodified environment, to pass to the command under test.
    """

    def install(script: str | None) -> dict[str, str]:
        env = dict(os.environ)
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        if script is None:
            monkeypatch.setenv("PATH", str(bin_dir))
        else:
            ps = bin_dir / "ps"
            ps.write_text(f"#!/bin/sh\n{script}\n")
            ps.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{env['PATH']}")
        return env

    return install


BROKEN_PS = pytest.mark.parametrize(
    "script",
    [
        None,
        "exit 1",
        "echo 'not numbers'",
        "echo 12",
        r"printf '\377'",
        "exit 0",
        "exec sleep 20",
    ],
    ids=["missing", "non-zero", "words", "one-column", "not-utf8", "empty", "hangs"],
)


class TestMemoryLimit:
    def test_allocating_child_is_stopped_well_before_timeout(self, tmp_path):
        start = time.monotonic()
        with pytest.raises(MemoryLimitExceeded, match="over the 100 MB limit"):
            run_shell(_alloc_command(), cwd=tmp_path, timeout=LONG_TIMEOUT, memory_limit=100)
        assert time.monotonic() - start < CHILD_MAX_SECONDS / 2

    def test_works_without_timeout(self, tmp_path):
        with pytest.raises(MemoryLimitExceeded):
            run_shell(_alloc_command(), cwd=tmp_path, timeout=None, memory_limit=100)

    def test_exception_is_not_a_timeout(self):
        assert not issubclass(MemoryLimitExceeded, subprocess.TimeoutExpired)

    def test_timeout_under_limit_still_raises_timeout_expired(self, orphan_probe, tmp_path):
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_shell(
                f"echo started; {orphan_probe.command('grandchild')}",
                capture_output=True,
                cwd=tmp_path,
                timeout=TIMEOUT,
                memory_limit=1000,
            )
        assert excinfo.value.timeout == TIMEOUT
        assert excinfo.value.stdout == b"started\n"
        assert orphan_probe.alive() == []

    def test_no_process_survives_memory_stop(self, orphan_probe, tmp_path):
        probe = orphan_probe.command("grandchild", "nosigterm")
        pid_file = shlex.quote(str(orphan_probe.pid_file))
        wait_started = f"while [ ! -f {pid_file} ]; do sleep 0.05; done"
        with pytest.raises(MemoryLimitExceeded):
            run_shell(
                f"{probe} & {wait_started}; {_alloc_command()}",
                cwd=tmp_path,
                timeout=LONG_TIMEOUT,
                memory_limit=150,
            )
        assert len(orphan_probe.pids()) == 2
        assert orphan_probe.alive() == []

    def test_sums_children_that_are_each_under_the_limit(self, tmp_path):
        limit = 150
        alone = run_shell(
            _alloc_command(60, 1.5), cwd=tmp_path, timeout=LONG_TIMEOUT, memory_limit=limit
        )
        assert alone.returncode == 0
        children = " ".join(f"{_alloc_command(60)} &" for _ in range(4))
        with pytest.raises(MemoryLimitExceeded):
            run_shell(f"{children} wait", cwd=tmp_path, timeout=LONG_TIMEOUT, memory_limit=limit)

    def test_result_has_the_peak(self, tmp_path, monkeypatch):
        readings = [50, 90, None, 70]

        def read(*args):
            if len(readings) == 1:
                (tmp_path / "done").touch()
            reading = readings.pop(0) if readings else None
            return reading and reading * 1024

        monkeypatch.setattr(shell, "_group_rss_kb", read)
        command = "while [ ! -f done ]; do sleep 0.05; done"
        result = run_shell(command, cwd=tmp_path, timeout=LONG_TIMEOUT, memory_limit=1000)
        assert result.peak_memory_mb == 90
        assert run_shell("true", cwd=tmp_path, timeout=LONG_TIMEOUT).peak_memory_mb == 0

    @pytest.mark.parametrize("text", [True, False], ids=["text", "bytes"])
    @pytest.mark.parametrize("code", [0, 3])
    def test_result_under_limit_matches_unlimited_run(self, tmp_path, code, text):
        command = f"echo out; echo err >&2; sleep 0.3; echo more; exit {code}"
        kwargs = {"capture_output": True, "text": text, "cwd": tmp_path, "timeout": LONG_TIMEOUT}
        limited = run_shell(command, memory_limit=1000, **kwargs)
        unlimited = run_shell(command, **kwargs)
        assert vars(limited) == vars(unlimited)
        assert limited.returncode == code

    def test_output_larger_than_pipe_buffer_is_complete(self, tmp_path):
        script = (
            "import sys, time\n"
            "for i in range(5):\n"
            "    sys.stdout.write(str(i) * 1_000_000); sys.stdout.flush()\n"
            "    sys.stderr.write(str(i) * 1_000_000); sys.stderr.flush()\n"
            "    time.sleep(0.1)\n"
        )
        result = run_shell(
            shlex.join([sys.executable, "-c", script]),
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=LONG_TIMEOUT,
            memory_limit=1000,
        )
        expected = "".join(str(i) * 1_000_000 for i in range(5))
        assert result.returncode == 0
        # Compare outside `assert`, which would try to diff megabytes on failure.
        same = (result.stdout == expected, result.stderr == expected)
        assert same == (True, True)

    def test_ps_runs_only_when_limit_is_set(self, fake_ps, tmp_path):
        marker = tmp_path / "ps-ran"
        env = fake_ps(f"echo ran > {shlex.quote(str(marker))}; echo '1 1'")
        for kwargs in ({}, {"memory_limit": 0}):
            run_shell("sleep 0.5", cwd=tmp_path, env=env, timeout=LONG_TIMEOUT, **kwargs)
            assert not marker.exists()
        run_shell("sleep 0.5", cwd=tmp_path, env=env, timeout=LONG_TIMEOUT, memory_limit=1000)
        assert marker.exists()

    @pytest.mark.parametrize("interrupted_in", ["communicate", "memory read"])
    def test_keyboard_interrupt_kills_group_and_propagates(
        self, orphan_probe, tmp_path, monkeypatch, interrupted_in
    ):
        def interrupted(*args, **kwargs):
            orphan_probe.wait_started()
            raise KeyboardInterrupt

        if interrupted_in == "communicate":
            monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
        else:
            monkeypatch.setattr(shell, "_group_rss_kb", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run_shell(
                orphan_probe.command("grandchild"), cwd=tmp_path, timeout=30, memory_limit=1000
            )
        assert orphan_probe.alive() == []


class TestSlowPs:
    """A busy machine can make `ps` take seconds; the limit must hold there too (#674)."""

    def test_slow_reading_still_stops_the_command(self, fake_ps, tmp_path, capsys):
        env = fake_ps(f'sleep 1.5; exec {shutil.which("ps")} "$@"')
        with pytest.raises(MemoryLimitExceeded, match="over the 100 MB limit"):
            run_shell(
                _alloc_command(), cwd=tmp_path, env=env, timeout=LONG_TIMEOUT, memory_limit=100
            )
        assert capsys.readouterr().err == ""

    def test_stuck_ps_does_not_delay_the_timeout(self, fake_ps, orphan_probe, tmp_path):
        env = fake_ps("exec sleep 20")
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_shell(
                orphan_probe.command("grandchild"),
                cwd=tmp_path,
                env=env,
                timeout=TIMEOUT,
                memory_limit=1000,
            )
        assert time.monotonic() - start < TIMEOUT + shell._PS_TIMEOUT_SECONDS / 2
        assert excinfo.value.timeout == TIMEOUT
        assert orphan_probe.alive() == []

    def test_reading_cut_short_by_the_timeout_does_not_warn(self, fake_ps, capsys):
        fake_ps("exec sleep 20")
        assert shell._group_rss_kb(7, max_wait=0.05) is None
        assert capsys.readouterr().err == ""


class TestUnreadableMemory:
    @pytest.fixture(autouse=True)
    def short_ps_timeout(self, monkeypatch):
        """Let the `ps` that hangs count as stuck while the short commands here still run."""
        monkeypatch.setattr(shell, "_PS_TIMEOUT_SECONDS", 0.3)

    @BROKEN_PS
    def test_warns_once_across_runs_that_finish_normally(self, fake_ps, tmp_path, capsys, script):
        env = fake_ps(script)
        for _ in range(2):
            result = run_shell(
                "sleep 0.5; echo done; exit 3",
                capture_output=True,
                text=True,
                cwd=tmp_path,
                env=env,
                timeout=LONG_TIMEOUT,
                memory_limit=1,
            )
            assert (result.returncode, result.stdout, result.stderr) == (3, "done\n", "")
        err = capsys.readouterr().err
        assert err.count("\n") == 1
        assert err.startswith("Warning: cannot read process memory")

    @BROKEN_PS
    def test_timeout_is_still_enforced(self, fake_ps, orphan_probe, tmp_path, capsys, script):
        env = fake_ps(script)
        with pytest.raises(subprocess.TimeoutExpired):
            run_shell(
                orphan_probe.command("grandchild", "nosigterm"),
                cwd=tmp_path,
                env=env,
                timeout=TIMEOUT,
                memory_limit=1,
            )
        assert len(orphan_probe.pids()) == 2
        assert orphan_probe.alive() == []
        assert capsys.readouterr().err.count("\n") == 1


class TestGroupRss:
    def test_sums_only_the_given_group(self, fake_ps):
        fake_ps("echo '  7 100'; echo '  8 5000'; echo ' 7   23'")
        assert shell._group_rss_kb(7) == 123

    def test_group_without_processes_uses_nothing(self, fake_ps, capsys):
        fake_ps("echo '8 5000'")
        assert shell._group_rss_kb(7) == 0
        assert capsys.readouterr().err == ""

    def test_reads_real_ps(self, capsys):
        assert shell._group_rss_kb(os.getpgrp()) > 1024
        assert shell.group_memory_readable()
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("script", ["exit 1", "echo '0 5000'"], ids=["broken", "not-listed"])
    def test_group_memory_is_not_readable(self, fake_ps, script):
        fake_ps(script)
        assert not shell.group_memory_readable()


@pytest.fixture()
def stop_after():
    """Return a function giving an event that another thread sets once `wait_ready()` returns."""
    threads = []

    def start(wait_ready) -> threading.Event:
        stop = threading.Event()

        def set_when_ready():
            wait_ready()
            stop.set()

        threads.append(threading.Thread(target=set_when_ready))
        threads[-1].start()
        return stop

    yield start
    for thread in threads:
        thread.join()


class TestStop:
    @pytest.mark.parametrize("memory_limit", [0, 1000])
    @pytest.mark.parametrize("timeout", [None, LONG_TIMEOUT])
    @pytest.mark.parametrize("capture_output", [True, False], ids=["captured", "not-captured"])
    def test_kills_group_and_reaps_shell(
        self, orphan_probe, stop_after, tmp_path, memory_limit, timeout, capture_output
    ):
        start = time.monotonic()
        with pytest.raises(CommandStopped, match="was stopped"):
            run_shell(
                f"echo $$ > shell.pid; {orphan_probe.command('grandchild', 'nosigterm')}",
                cwd=tmp_path,
                timeout=timeout,
                capture_output=capture_output,
                memory_limit=memory_limit,
                stop=stop_after(orphan_probe.wait_started),
            )
        assert time.monotonic() - start < 15  # the probe sleeps for 30 seconds
        # A killed process that nobody waited for could still be signalled.
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "shell.pid").read_text()), 0)
        assert len(orphan_probe.pids()) == 2
        assert orphan_probe.alive() == []

    def test_stuck_ps_does_not_delay_the_stop(
        self, fake_ps, orphan_probe, stop_after, tmp_path, capsys
    ):
        marker = tmp_path / "ps-ran"
        env = fake_ps(f"echo ran > {shlex.quote(str(marker))}; exec sleep 20")
        stopped_at = []

        def wait_for_ps():
            orphan_probe.wait_started()
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            stopped_at.append(time.monotonic())

        with pytest.raises(CommandStopped):
            run_shell(
                orphan_probe.command("grandchild"),
                cwd=tmp_path,
                env=env,
                timeout=None,
                memory_limit=1000,
                stop=stop_after(wait_for_ps),
            )
        assert time.monotonic() - stopped_at[0] < shell._PS_TIMEOUT_SECONDS / 4
        assert marker.exists()
        assert orphan_probe.alive() == []
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("memory_limit", [0, 1000])
    def test_already_set_event_never_runs_the_command(self, tmp_path, memory_limit):
        stop = threading.Event()
        stop.set()
        with (
            patch("autoloop.shell.subprocess.Popen", wraps=subprocess.Popen) as popen,
            pytest.raises(CommandStopped),
        ):
            run_shell(
                "touch marker", cwd=tmp_path, timeout=TIMEOUT, memory_limit=memory_limit, stop=stop
            )
        popen.assert_not_called()
        assert not (tmp_path / "marker").exists()

    def test_exception_is_not_a_timeout_or_memory_stop(self):
        assert not issubclass(CommandStopped, (subprocess.TimeoutExpired, MemoryLimitExceeded))


class TestUnsetStop:
    """An event that is never set changes nothing."""

    @pytest.mark.parametrize("memory_limit", [0, 1000])
    @pytest.mark.parametrize("text", [True, False], ids=["text", "bytes"])
    def test_result_matches_run_without_stop(self, tmp_path, memory_limit, text):
        command = "echo out; echo err >&2; sleep 0.3; echo more; exit 3"
        kwargs = {
            "capture_output": True,
            "text": text,
            "cwd": tmp_path,
            "timeout": LONG_TIMEOUT,
            "memory_limit": memory_limit,
        }
        with_stop = run_shell(command, stop=threading.Event(), **kwargs)
        assert vars(with_stop) == vars(run_shell(command, **kwargs))
        assert with_stop.returncode == 3

    @pytest.mark.parametrize("memory_limit", [0, 1000])
    def test_timeout_reports_the_callers_timeout(self, orphan_probe, tmp_path, memory_limit):
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_shell(
                f"echo started; {orphan_probe.command('grandchild')}",
                capture_output=True,
                cwd=tmp_path,
                timeout=TIMEOUT,
                memory_limit=memory_limit,
                stop=threading.Event(),
            )
        assert excinfo.value.timeout == TIMEOUT
        assert excinfo.value.stdout == b"started\n"
        assert orphan_probe.alive() == []

    def test_memory_limit_still_applies(self, tmp_path):
        with pytest.raises(MemoryLimitExceeded, match="over the 100 MB limit"):
            run_shell(
                _alloc_command(),
                cwd=tmp_path,
                timeout=LONG_TIMEOUT,
                memory_limit=100,
                stop=threading.Event(),
            )
