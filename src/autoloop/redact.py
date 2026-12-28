"""Prepare test output for GitHub comments, which can be public.

This is a safety net, not a guarantee: only secrets that are in AutoLoop's own environment,
under a name that says so, can be recognized.
"""

from __future__ import annotations

import json
import os
import pwd
import re
from pathlib import Path
from urllib.parse import quote

# Work on the end of very long output only. Comments keep far less than this.
MAX_CHARS = 64 * 1024

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)
_MIN_SECRET_CHARS = 8
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# gh can't be started with a NUL character in an argument; the others only garble a comment.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _secret_values() -> set[str]:
    """Return the secrets in the environment, in each form in which output may show them."""
    secrets: set[str] = set()
    for name, raw in os.environ.items():
        value = raw.replace("\r\n", "\n").strip()
        if len(value) < _MIN_SECRET_CHARS or not _SECRET_NAME.search(name):
            continue
        # The lines of a value such as a private key are often indented or quoted.
        lines = [line.strip() for line in value.split("\n")]
        secrets.update(line for line in lines if len(line) >= _MIN_SECRET_CHARS)
        secrets |= {value, repr(value)[1:-1], json.dumps(value)[1:-1], quote(value, safe="")}
    return secrets


def _mask_secrets(text: str) -> str:
    """Replace each secret with `***`, also one that is wrapped over several lines."""
    # Longest first, so that a secret which contains a shorter one is replaced as a whole.
    secrets = sorted(_secret_values(), key=len, reverse=True)
    if not secrets:
        return text
    # The next line can start with spaces, or with the `E` or `>` that pytest puts first.
    line_break = r"(?:\\?\n[ \t]*(?:[E>][ \t]+)?)?"
    wrapped = (line_break.join(map(re.escape, secret)) for secret in secrets)
    return re.sub("|".join(wrapped), "***", text)


def _home_folders() -> list[str]:
    """Return $HOME and the home folder of the user's account. Either can be missing."""
    homes = [os.environ.get("HOME", "")]
    try:
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return homes


def _shorten_folders(text: str, work_dir: Path | None) -> str:
    """Replace the work folder with `.` and the home folder with `~`."""
    short: dict[str, str] = {}
    for folder, name in [*((home, "~") for home in _home_folders()), (str(work_dir or "."), ".")]:
        if not folder or (name == "~" and not os.path.isabs(folder)):
            continue
        for path in (os.path.abspath(folder), os.path.realpath(folder)):
            if path != "/":
                short[path] = name
    # Longest first, because the work folder is usually inside the home folder.
    for path in sorted(short, key=len, reverse=True):
        # Not /home/ann in /home/anna.
        text = re.sub(re.escape(path) + r"(?![\w-])", short[path], text)
    return text


def clean_output(text: str, work_dir: Path | None = None) -> str:
    """Return the end of a command's output without secrets, private paths and control codes.

    Clean before cutting: a secret that is cut in two is not recognized any more.
    """
    cut = len(text) > MAX_CHARS
    text = text[-MAX_CHARS:].replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", _ANSI_ESCAPE.sub("", text))
    if cut:
        # The first line may start in the middle of a secret.
        first_line, newline, rest = text.partition("\n")
        text = rest if newline else first_line
    return _shorten_folders(_mask_secrets(text), work_dir)


def code_block(text: str) -> str:
    """Return *text* as a Markdown code block that no backticks in it can end."""
    longest = max(map(len, re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"
