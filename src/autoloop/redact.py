"""Prepare text for GitHub, where it can be public.

`publishable` goes around every text that AutoLoop posts. `clean_output` is for command output
that is cut to a length later.

This is a safety net, not a guarantee. Recognized are only secrets that are in AutoLoop's own
environment, under a name that says so, and tokens with a well-known shape. An encoded secret,
such as base64, is not recognized.
"""

from __future__ import annotations

import json
import os
import pwd
import re
from pathlib import Path
from urllib.parse import quote, unquote

# Work on the end of very long output only. Comments keep far less than this.
MAX_CHARS = 64 * 1024

# AUTH and PAT only as whole words: PATH and GIT_AUTHOR_NAME are no secrets.
_SECRET_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|(?:^|_)(?:AUTH|PAT)(?:_|$)", re.IGNORECASE
)
_MIN_SECRET_CHARS = 8
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# Tokens of GitHub, GitLab, Anthropic, OpenRouter, OpenAI, Slack, AWS and Google.
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"gh[opusr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[\w-]{20,}(?:\.[\w-]+)*"
    r"|sk-(?:ant|or|proj)-[\w-]{20,}|xox[a-z]-[\w-]{10,}"
    r"|AKIA[A-Z0-9]{16}|AIza[\w-]{35}"
    r")",
    re.ASCII,
)
_BEARER = re.compile(r"\b(Bearer\s+)[\w.~+/=-]{20,}", re.IGNORECASE | re.ASCII)
# scheme://user:password@host. The password ends at the last @ before a slash or a space.
_URL_LOGIN = re.compile(r"://[^\s/@:]*:([^\s/]+)@")
# pytest's default temporary folder, wherever it is.
_PYTEST_FOLDER = re.compile(r"""pytest-of-[^\s/\\'"`<>()\[\]{},;:]+""")
# gh can't be started with a NUL character in an argument; the others only garble a comment.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _secret_values() -> set[str]:
    """Return the secrets in the environment, in each form in which output may show them."""
    secrets: set[str] = set()
    for name, raw in os.environ.items():
        value = raw.replace("\r\n", "\n").strip()
        if login := _URL_LOGIN.search(value):
            # The URL itself is no secret, but its password can also be shown alone.
            passwords = {login[1], unquote(login[1])}
            secrets.update(p for p in passwords if len(p) >= _MIN_SECRET_CHARS)
        if len(value) < _MIN_SECRET_CHARS or not _SECRET_NAME.search(name):
            continue
        # The lines of a value such as a private key are often indented or quoted.
        lines = [line.strip() for line in value.split("\n")]
        secrets.update(line for line in lines if len(line) >= _MIN_SECRET_CHARS)
        secrets |= {value, repr(value)[1:-1], json.dumps(value)[1:-1], quote(value, safe="")}
    return secrets


def _mask_secrets(text: str) -> str:
    """Replace secrets and known kinds of tokens with `***`."""
    text = _URL_LOGIN.sub("://***@", _mask_environment(text))
    count = 1
    while count:  # a token right behind another one shows only when the first is gone
        text, count = _TOKEN.subn("***", text)
    return _BEARER.sub(r"\1***", text)


def _mask_environment(text: str) -> str:
    """Replace each secret of the environment, also one that is wrapped over several lines."""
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


def _shorten_folders(text: str, work_dir: Path | None = None) -> str:
    """Replace the home folder with `~`, *work_dir* with `.`, and the name in pytest's folder."""
    short: dict[str, str] = {}
    folders = [(home, "~") for home in _home_folders()]
    if work_dir is not None:
        folders.append((str(work_dir), "."))
    for folder, name in folders:
        if not folder or (name == "~" and not os.path.isabs(folder)):
            continue
        for path in (os.path.abspath(folder), os.path.realpath(folder)):
            if path != "/":
                short[path] = name
    # Longest first, because the work folder is usually inside the home folder.
    for path in sorted(short, key=len, reverse=True):
        # Not /home/ann in /home/anna.
        text = re.sub(re.escape(path) + r"(?![\w-])", short[path], text)
    return _PYTEST_FOLDER.sub("pytest-of-user", text)


def _drop_control_codes(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS.sub("", _ANSI_ESCAPE.sub("", text))


def publishable(text: str) -> str:
    """Return *text* without secrets, private paths and control codes.

    Use this in the `gh` command itself, for every text from a model, a command or a file path.
    A test checks that. Text that a person wrote and AutoLoop only passes on stays as it is.
    """
    return _shorten_folders(_mask_secrets(_drop_control_codes(text)))


def clean_output(text: str, work_dir: Path | None = None) -> str:
    """Return the end of a command's output without secrets, private paths and control codes.

    Clean before cutting: a secret that is cut in two is not recognized any more.
    """
    cut = len(text) > MAX_CHARS
    text = _drop_control_codes(text[-MAX_CHARS:])
    if cut:
        # The first line may start in the middle of a secret.
        first_line, newline, rest = text.partition("\n")
        text = rest if newline else first_line
    return _shorten_folders(_mask_secrets(text), work_dir or Path("."))


def code_block(text: str) -> str:
    """Return *text* as a Markdown code block that no backticks in it can end."""
    longest = max(map(len, re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"
