"""See every `gh` command that AutoLoop starts while the tests run, however it was put together.

test_gitlab_calls.py reads the source for them, and can't read everything. Python itself tells
about each call here, so it doesn't matter whether `subprocess.run` is real or a stand-in. Only
the processes that a test starts aren't seen.
"""

import re
import shlex
import subprocess
import sys
import types
from pathlib import Path

from autoloop import gitlab, shell

SOURCE = str(Path(gitlab.__file__).parent)
_TOOL = 4  # free for anybody, see `sys.monitoring`
_BUILT_IN = (
    types.BuiltinFunctionType,
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
)
_SHELL_COMMAND = re.compile(r"(?:^|[;&|(]\s*)(gh [^;&|)]+)")
_POPEN = subprocess.Popen  # some tests put something else in its place

unknown: set[str] = set()  # what GitLab has no answer for, and where it was asked


def _commands(function: object, argument: object) -> list[list[str]]:
    """Return the `gh` commands in the first argument of a call."""
    if isinstance(argument, (list, tuple)) and argument and argument[0] == "gh":
        return [list(map(str, argument[1:]))]
    # Many texts speak of `gh`, such as the permission rules for the agent.
    starts = (subprocess.run, subprocess.Popen, shell.run_shell)
    if isinstance(argument, str) and any(function is start for start in starts):
        try:
            return [shlex.split(text)[1:] for text in _SHELL_COMMAND.findall(argument)]
        except ValueError:  # not a command
            return []
    return []


def _on_call(code: types.CodeType, offset: int, function: object, argument: object) -> object:
    if not code.co_filename.startswith(SOURCE) or code.co_filename.endswith("gitlab.py"):
        return sys.monitoring.DISABLE  # never tell about this place again
    if isinstance(function, _BUILT_IN):
        return sys.monitoring.DISABLE
    if isinstance(function, type) and not issubclass(function, _POPEN):
        return sys.monitoring.DISABLE
    # Since Python 3.15, `(... for part in parts)` counts as a call with `parts`.
    if getattr(function, "__name__", "") == "<genexpr>":
        return sys.monitoring.DISABLE
    for command in _commands(function, argument):
        for part in gitlab.find_unknown(command):
            # Without a config file there is no repo, and so nothing says that it is on GitLab.
            if part not in gitlab.NOT_ON_GITLAB and not part.endswith(" without --repo"):
                unknown.add(f"gh {part} ({Path(code.co_filename).name}:{code.co_name})")
    return None


def start() -> None:
    events = sys.monitoring.events.CALL
    sys.monitoring.use_tool_id(_TOOL, "gh-net")
    sys.monitoring.register_callback(_TOOL, events, _on_call)
    sys.monitoring.set_events(_TOOL, events)
